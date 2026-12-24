"""GSD-306: cooling-off period, hygiene report, and split local/NAS deletion.

Synthetic sessions only: no network, no real NAS.  The NAS is stood in with a
local folder (``nas_archive_local_root``), the same way the GSD-311 tests do.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from domestic_soul_sniper import cli, web
from domestic_soul_sniper.backup import evict_local_raws
from domestic_soul_sniper.config import UserConfig, load_config, save_config
from domestic_soul_sniper.paths import DEFAULT_KEPT_RAW_REMOTE_ROOT
from domestic_soul_sniper.purge import (
    PURGE_CONFIRM,
    hygiene,
    purge_plan,
    purge_rejected_masters,
)
from domestic_soul_sniper.session import (
    Session,
    load_session,
    save_session,
    session_yaml_path,
)
from domestic_soul_sniper.status import build_status, format_human, to_json

RAW_NAMES = (
    "20261208_120001_X-E3_DSCF1001.RAF",
    "20261208_120002_X-E3_DSCF1002.RAF",
    "20261208_120003_X-E3_DSCF1003.RAF",
)
KEPT, REJECTED, UNDECIDED = "DSCF1001", "DSCF1002", "DSCF1003"
DAY = 86400.0


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cfg(tmp_path: Path, nas_root: Path | None = None, days: int = 30) -> UserConfig:
    return UserConfig(
        creator="t",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        cooling_off_days=days,
        nas_archive_root="/volume1/Photo Archive/domestic-soul-sniper/sessions",
        nas_archive_local_root=str(nas_root) if nas_root else "",
        raw_backup_enabled=True,
    )


def _session(tmp_path: Path, *, nas_root: Path | None = None) -> Session:
    """A synthetic copied session: one kept, one rejected, one undecided frame."""
    root = tmp_path / "archive" / "2026" / "2026-12-08-test"
    session = Session(name="test", date="2026-12-08", path=str(root))
    session.ensure_dirs()
    source = tmp_path / "card"
    source.mkdir(exist_ok=True)
    session.source = str(source)

    for name in RAW_NAMES:
        stem = Path(name).stem
        raw = session.raw_dir() / name
        raw.write_bytes(f"raw {name} ".encode() + b"x" * 64)
        (source / name.split("_")[-1]).write_bytes(b"original card bytes")
        (session.proof_neutral_dir() / f"{stem}.jpg").write_bytes(f"proof {stem}".encode())
        (session.graded_dir() / f"{stem}.jpg").write_bytes(f"graded {stem}".encode())
        (session.export_print_dir() / f"{stem}_print.jpg").write_bytes(
            f"print {stem}".encode()
        )
        (session.export_web_dir() / f"{stem}_web.jpg").write_bytes(f"web {stem}".encode())
        session.checksums[name] = _sha(raw)

    # Kept = selects/, rejected = rejects/, undecided = neither.
    (session.selects_dir() / KEPT).touch()
    reject_marker = session.rejects_dir() / REJECTED
    reject_marker.touch()

    if nas_root is not None:
        nas_raw = nas_root / "2026" / root.name / "raw"
        nas_raw.mkdir(parents=True, exist_ok=True)
        for name in RAW_NAMES:
            (nas_raw / name).write_bytes((session.raw_dir() / name).read_bytes())
        session.raw_backup = {
            "status": "verified",
            "verified": True,
            "backed_up_at": "2026-12-08T12:00:00",
            "local": "raw",
            "nas_relative": f"2026/{root.name}/raw",
            "nas": str(nas_raw),
            "host": None,
            "root": str(nas_root),
            "files": len(RAW_NAMES),
            "verified_files": len(RAW_NAMES),
        }
    save_session(session)
    return session


def _age_reject(session: Session, days: float, stem: str = REJECTED) -> None:
    stamp = time.time() - days * DAY
    os.utime(session.rejects_dir() / stem, (stamp, stamp))


def _artifacts(session: Session, stem: str) -> list[Path]:
    directories = (
        session.raw_dir(),
        session.proof_neutral_dir(),
        session.graded_dir(),
        session.export_print_dir(),
        session.export_web_dir(),
    )
    return [p for directory in directories for p in directory.glob(f"*{stem}*")]


# ---------------------------------------------------------------------------
# Cooling-off gating
# ---------------------------------------------------------------------------


def test_cooling_off_gates_purge_and_session_can_override(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)  # config says 30 days
    session = _session(tmp_path)

    # Fresh reject: nothing is purge-eligible and a confirmed run deletes nothing.
    report = hygiene(session, cfg=cfg)
    assert report["cooling_off_days"] == 30
    assert report["cooling_off_source"] == "config"
    assert report["purge_eligible"]["count"] == 0
    assert report["rejects_waiting"]["count"] == 1
    assert report["rejects_waiting"]["items"][0]["reason"] == "cooling-off"
    assert report["purge_eligible"]["bytes"] == 0
    result = purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    assert result["files"] == 0
    assert result["manifest"] is None
    assert len(_artifacts(session, REJECTED)) == 5
    assert not list(session.logs_dir().glob("purge-manifest-*.json"))

    # 31 days later the same reject is eligible.
    _age_reject(session, 31)
    report = hygiene(session, cfg=cfg)
    assert report["purge_eligible"]["count"] == 1
    assert report["purge_eligible"]["images"] == [Path(RAW_NAMES[1]).stem]
    assert report["rejects_waiting"]["count"] == 0
    expected_bytes = sum(p.stat().st_size for p in _artifacts(session, REJECTED))
    assert report["purge_eligible"]["bytes"] == expected_bytes

    # Per-shoot override wins: 45 days holds a 40-day-old reject back.
    _age_reject(session, 40)
    session.cooling_off_days = 45
    save_session(session)
    report = hygiene(session, cfg=cfg)
    assert report["cooling_off_days"] == 45
    assert report["cooling_off_source"] == "session"
    assert report["purge_eligible"]["count"] == 0
    assert purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)["files"] == 0

    # A shorter override lets a 2-day-old reject through even with config 30.
    session.cooling_off_days = 1
    save_session(session)
    _age_reject(session, 2)
    report = hygiene(session, cfg=cfg)
    assert report["cooling_off_days"] == 1
    assert report["cooling_off_source"] == "session"
    assert report["purge_eligible"]["count"] == 1

    # Reload keeps the override.
    assert load_session(session.path).cooling_off_days == 1


def test_missing_reject_time_blocks_that_frame(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    os.utime(session.rejects_dir() / REJECTED, (0, 0))  # mtime 0 = no usable time

    report = hygiene(session, cfg=cfg)
    assert report["purge_eligible"]["count"] == 0
    assert report["rejects_waiting"]["items"][0]["reason"] == "missing reject time"
    result = purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    assert result["files"] == 0
    assert len(_artifacts(session, REJECTED)) == 5


def test_keepers_must_have_exports_before_any_purge(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    _age_reject(session, 40)

    # Drop one keeper export: the gate closes for every reject in the shoot.
    keeper_print = session.export_print_dir() / f"{_stem(KEPT)}_print.jpg"
    keeper_print.unlink()
    report = hygiene(session, cfg=cfg)
    assert report["keepers_exported"] is False
    assert report["missing_exports"] == [f"export/print/{_stem(KEPT)}_print.jpg"]
    assert report["purge_eligible"]["count"] == 0
    assert any("keepers not exported" in b for b in report["blocked"])

    with pytest.raises(RuntimeError, match="keepers not exported"):
        purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    assert len(_artifacts(session, REJECTED)) == 5

    # Restoring the export opens the gate again.
    keeper_print.write_bytes(f"print {_stem(KEPT)}".encode())
    report = hygiene(session, cfg=cfg)
    assert report["keepers_exported"] is True
    assert report["purge_eligible"]["count"] == 1


def test_config_cooling_off_days_default_and_round_trip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("creator: Test\n", encoding="utf-8")
    loaded = load_config(cfg_path)
    assert loaded is not None
    assert loaded.cooling_off_days == 30
    assert loaded.kept_raw_root == ""

    save_config(UserConfig(cooling_off_days=14, kept_raw_root="/nas/kept"), cfg_path)
    again = load_config(cfg_path)
    assert again is not None
    assert again.cooling_off_days == 14
    assert again.kept_raw_root == "/nas/kept"

    cfg_path.write_text("cooling_off_days: -3\n", encoding="utf-8")
    assert load_config(cfg_path).cooling_off_days == 0  # zero = no wait
    cfg_path.write_text("cooling_off_days: junk\n", encoding="utf-8")
    assert load_config(cfg_path).cooling_off_days == 30


def test_dual_variant_keepers_need_both_variant_exports(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, days=30)
    session = _session(tmp_path)
    session.color_stock = "pro-neg-hi"
    for kind, suffix in (("graded", ""), ("export/print", "_print"), ("export/web", "_web")):
        for variant in ("mono", "color"):
            folder = session.root() / kind / variant
            folder.mkdir(parents=True, exist_ok=True)
            for name in RAW_NAMES:
                stem = Path(name).stem
                (folder / f"{stem}{suffix}.jpg").write_bytes(
                    f"{kind} {variant} {stem}".encode()
                )
    # Both variant exports exist for every frame: gate is open.
    save_session(session)
    _age_reject(session, 40)
    assert hygiene(session, cfg=cfg)["keepers_exported"] is True

    # Remove the keeper's color web export: the gate closes for the whole shoot.
    (session.root() / "export" / "web" / "color" / f"{_stem(KEPT)}_web.jpg").unlink()
    report = hygiene(session, cfg=cfg)
    assert report["keepers_exported"] is False
    assert report["missing_exports"] == [
        f"export/web/color/{_stem(KEPT)}_web.jpg"
    ]
    assert report["purge_eligible"]["count"] == 0
    plan = purge_plan(session, cfg=cfg)
    assert plan["files"] == 0
    assert "DSCF1001" not in "".join(plan["eligible_images"])


def _stem(code: str) -> str:
    return f"20261208_12000{code[-1]}_X-E3_{code}"


def test_referenced_session_is_never_purged(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    originals = tmp_path / "originals"
    originals.mkdir()
    for name in RAW_NAMES:
        (originals / name).write_bytes((session.raw_dir() / name).read_bytes())
    session.source_mode = "referenced"
    session.source_paths = {Path(n).stem: str(originals / n) for n in RAW_NAMES}
    for raw in list(session.raw_dir().iterdir()):
        raw.unlink()
    _age_reject(session, 40)
    save_session(session)

    report = hygiene(session, cfg=cfg)
    assert report["purge_eligible"]["count"] == 0
    assert any("referenced session" in b for b in report["blocked"])
    with pytest.raises(RuntimeError, match="referenced session"):
        purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    assert sorted(p.name for p in originals.iterdir()) == sorted(RAW_NAMES)


# ---------------------------------------------------------------------------
# Dry run accuracy + deletion manifest contents
# ---------------------------------------------------------------------------


def test_dry_run_lists_every_file_and_a_real_run_matches_the_manifest(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path, tmp_path / "nas")
    session = _session(tmp_path, nas_root=tmp_path / "nas")
    _age_reject(session, 40)
    expected_files = _artifacts(session, REJECTED)
    assert len(expected_files) == 5
    before_manifest = sorted(p.name for p in session.logs_dir().glob("purge-manifest-*"))
    assert before_manifest == []

    # Dry run: lists every file with sha256 and bytes, deletes nothing.
    plan = purge_plan(session, cfg=cfg)
    assert plan["dry_run"] is True
    assert plan["files"] == 5
    assert plan["images"] == 1
    assert plan["bytes"] == sum(p.stat().st_size for p in expected_files)
    assert sorted(e["relative"] for e in plan["entries"]) == sorted(
        str(p.relative_to(session.root())) for p in expected_files
    )
    by_path = {Path(e["path"]): e for e in plan["entries"]}
    for path in expected_files:
        assert by_path[path]["sha256"] == _sha(path)
        assert by_path[path]["bytes"] == path.stat().st_size
    assert plan["nas"]["performed"] is False
    assert plan["nas"]["targets"] == [
        str(tmp_path / "nas" / "2026" / "2026-12-08-test" / "raw" / RAW_NAMES[1])
    ]
    assert len(_artifacts(session, REJECTED)) == 5
    assert not list(session.logs_dir().glob("purge-manifest-*.json"))

    dry = purge_rejected_masters(session, cfg=cfg, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["entries"] == plan["entries"]

    # A real run needs the confirmation word.
    with pytest.raises(RuntimeError, match="confirmation required"):
        purge_rejected_masters(session, cfg=cfg)
    assert len(_artifacts(session, REJECTED)) == 5

    # A stale reviewed count is refused.
    with pytest.raises(RuntimeError, match="review the dry run again"):
        purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM, expected_files=99)
    assert len(_artifacts(session, REJECTED)) == 5

    # Image count and file count can both pin the reviewed list; a changed
    # image count stops even a dry run before the owner sees a different list.
    with pytest.raises(RuntimeError, match="purge images changed"):
        purge_rejected_masters(session, cfg=cfg, dry_run=True, expected_images=99)
    with pytest.raises(RuntimeError, match="purge images changed"):
        purge_rejected_masters(
            session,
            cfg=cfg,
            confirm=PURGE_CONFIRM,
            expected_images=99,
            expected_files=plan["files"],
        )
    pinned = purge_rejected_masters(
        session,
        cfg=cfg,
        dry_run=True,
        expected_images=plan["images"],
        expected_files=plan["files"],
    )
    assert pinned["dry_run"] is True
    assert len(_artifacts(session, REJECTED)) == 5

    # Confirmed run deletes exactly what the dry run listed.
    result = purge_rejected_masters(
        session, cfg=cfg, confirm=PURGE_CONFIRM, expected_files=plan["files"]
    )
    assert result["files"] == 5
    assert result["images"] == 1
    assert result["raw"] == 1
    assert result["derivatives"] == 4
    assert result["bytes"] == plan["bytes"]
    assert sorted(result["deleted"]) == sorted(e["relative"] for e in plan["entries"])
    assert result["errors"] == []
    assert _artifacts(session, REJECTED) == []
    assert len(_artifacts(session, KEPT)) == 5
    assert len(_artifacts(session, UNDECIDED)) == 5
    assert (session.rejects_dir() / REJECTED).is_file()  # decision record stays

    manifest_path = Path(result["manifest"])
    assert manifest_path.is_file()
    assert manifest_path.name.startswith("purge-manifest-")
    manifest = json.loads(manifest_path.read_text())
    assert manifest["session"] == "test"
    assert manifest["confirmed"] == PURGE_CONFIRM
    assert manifest["cooling_off_days"] == 30
    assert manifest["cooling_off_source"] == "config"
    assert manifest["files"] == 5
    assert manifest["images"] == 1
    assert manifest["bytes_freed"] == plan["bytes"]
    assert manifest["created_at"].endswith("+00:00")
    datetime.fromisoformat(manifest["created_at"])
    assert manifest["errors"] == []
    assert manifest["nas"]["performed"] is False
    assert manifest["nas"]["targets"] == plan["nas"]["targets"]
    assert "never touches it" in manifest["nas"]["note"]
    assert sorted(manifest["entries"], key=lambda e: e["relative"]) == sorted(
        plan["entries"], key=lambda e: e["relative"]
    )
    for entry in manifest["entries"]:
        assert set(entry) == {
            "path",
            "relative",
            "kind",
            "stem",
            "bytes",
            "sha256",
        }
        assert not Path(entry["path"]).exists()

    log = (session.logs_dir() / "purge.log").read_text()
    assert "nas_deleted=0" in log
    assert "files=5" in log

    reloaded = load_session(session.path)
    assert reloaded.counts["raw"] == 2
    assert reloaded.counts["proof_neutral"] == 2
    assert reloaded.counts["export_print"] == 2
    assert RAW_NAMES[1] not in reloaded.checksums
    assert RAW_NAMES[0] in reloaded.checksums


# ---------------------------------------------------------------------------
# Split operations: local cache eviction never touches the NAS
# ---------------------------------------------------------------------------


def test_purge_after_local_evict_still_clears_rejected_derivatives(
    tmp_path: Path,
) -> None:
    """Evict the local cache first, then purge: only the leftover derivatives go."""
    nas_root = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas_root)
    session = _session(tmp_path, nas_root=nas_root)
    _age_reject(session, 40)
    nas_raw = nas_root / "2026" / "2026-12-08-test" / "raw"
    nas_before = {p.name: _sha(p) for p in nas_raw.iterdir()}

    evict_local_raws(session, cfg=cfg)
    assert list(session.raw_dir().glob("*.RAF")) == []

    # Frames are still known from their proofs; the kept RAW bytes are gone locally.
    report = hygiene(session, cfg=cfg)
    assert report["frames"] == {
        "total": 3,
        "kept": 1,
        "rejected": 1,
        "undecided": 1,
    }
    assert report["kept_raws"]["count"] == 1
    assert report["kept_raws"]["bytes"] == 0
    assert report["purge_eligible"]["count"] == 1
    assert report["purge_eligible"]["bytes"] == sum(
        p.stat().st_size for p in _artifacts(session, REJECTED)
    )

    plan = purge_plan(session, cfg=cfg)
    assert plan["files"] == 4  # proof + graded + print + web; the RAW is already gone
    assert "raw" not in {e["kind"] for e in plan["entries"]}
    assert plan["nas"]["targets"] == [str(nas_raw / RAW_NAMES[1])]

    result = purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    assert result["files"] == 4
    assert result["raw"] == 0
    assert _artifacts(session, REJECTED) == []
    assert len(_artifacts(session, KEPT)) == 4  # RAW already evicted
    # Instead of deleting the NAS master, the manifest names it for a deliberate sync.
    manifest = json.loads(Path(result["manifest"]).read_text())
    assert manifest["nas"]["targets"] == [str(nas_raw / RAW_NAMES[1])]
    assert {p.name: _sha(p) for p in nas_raw.iterdir()} == nas_before


def test_local_evict_never_touches_nas_and_purge_leaves_nas_alone(
    tmp_path: Path,
) -> None:
    nas_root = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas_root)
    session = _session(tmp_path, nas_root=nas_root)
    nas_raw = nas_root / "2026" / "2026-12-08-test" / "raw"
    nas_before = {p.name: _sha(p) for p in nas_raw.iterdir()}
    assert len(nas_before) == 3

    # (1) Local cache eviction removes local raw/ copies and nothing on the NAS.
    evicted = evict_local_raws(session, cfg=cfg)
    assert evicted["files"] == 3
    assert list(session.raw_dir().glob("*.RAF")) == []
    assert {p.name: _sha(p) for p in nas_raw.iterdir()} == nas_before
    assert sorted(p.name for p in nas_root.rglob("*") if p.is_file()) == sorted(
        nas_before
    )

    # (2) Rejected-master purge deletes local rejects only; NAS masters stay.
    other = _session(tmp_path / "second", nas_root=tmp_path / "second-nas")
    _age_reject(other, 40)
    nas2 = tmp_path / "second-nas" / "2026" / "2026-12-08-test" / "raw"
    nas2_before = {p.name: _sha(p) for p in nas2.iterdir()}
    result = purge_rejected_masters(other, cfg=cfg, confirm=PURGE_CONFIRM)
    assert result["files"] == 5
    assert result["nas"]["performed"] is False
    assert {p.name: _sha(p) for p in nas2.iterdir()} == nas2_before
    assert sorted(p.name for p in (tmp_path / "second-nas").rglob("*") if p.is_file()) == sorted(
        nas2_before
    )


# ---------------------------------------------------------------------------
# status --json hygiene block + kept RAW placement
# ---------------------------------------------------------------------------


def test_status_json_reports_hygiene_counts_and_bytes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    _age_reject(session, 40)

    status = build_status(session, cfg=cfg)
    hyg = status["hygiene"]
    assert hyg["frames"] == {
        "total": 3,
        "kept": 1,
        "rejected": 1,
        "undecided": 1,
    }
    undecided_raw = session.raw_dir() / RAW_NAMES[2]
    kept_raw = session.raw_dir() / RAW_NAMES[0]
    assert hyg["undecided"]["count"] == 1
    assert hyg["undecided"]["bytes"] == undecided_raw.stat().st_size
    assert hyg["kept_raws"]["count"] == 1
    assert hyg["kept_raws"]["bytes"] == kept_raw.stat().st_size
    assert hyg["purge_eligible"]["count"] == 1
    assert hyg["purge_eligible"]["bytes"] == sum(
        p.stat().st_size for p in _artifacts(session, REJECTED)
    )
    assert hyg["cooling_off_days"] == 30
    assert hyg["cooling_off_source"] == "config"
    assert hyg["keepers_exported"] is True

    # Kept RAWs go in their own tree outside the Plex folders (GSD-304).
    placement = hyg["kept_raw_placement"]
    assert placement["root"] == DEFAULT_KEPT_RAW_REMOTE_ROOT
    assert placement["relative"] == "2026/2026-12-08-test"
    assert placement["path"] == f"{DEFAULT_KEPT_RAW_REMOTE_ROOT}/2026/2026-12-08-test"
    assert "Plex" in placement["note"]
    assert "/volume1/Photo Archive/domestic-soul-sniper/" in placement["path"]
    assert "sessions" not in placement["path"].split("/")

    payload = json.loads(to_json(status))
    assert payload["hygiene"]["undecided"]["count"] == 1
    assert payload["hygiene"]["purge_eligible"]["count"] == 1
    assert payload["hygiene"]["kept_raws"]["count"] == 1
    human = format_human(status)
    assert "hygiene: undecided=1 purge-eligible=1" in human
    assert "kept-raw=1" in human


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_hygiene_and_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path, tmp_path / "nas", days=30)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)
    session = _session(tmp_path, nas_root=tmp_path / "nas")
    _age_reject(session, 40)
    sdir = session.root()

    rc = cli.main(["hygiene", str(sdir), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["purge_eligible"]["count"] == 1
    assert report["kept_raws"]["count"] == 1
    assert report["undecided"]["count"] == 1

    # Per-shoot override round-trips through session.yaml.
    rc = cli.main(["hygiene", str(sdir), "--cooling-off-days", "7"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "cooling-off=7d (session)" in out
    assert load_session(sdir).cooling_off_days == 7
    rc = cli.main(["hygiene", str(sdir), "--clear-cooling-off-days"])
    assert rc == 0
    assert "cooling-off=30d (config)" in capsys.readouterr().out
    assert load_session(sdir).cooling_off_days is None

    # Dry run lists the files and changes nothing.
    rc = cli.main(["purge", str(sdir), "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "purge dry run" in out
    assert "delete raw/20261208_120002_X-E3_DSCF1002.RAF" in out
    assert "nas targets" in out
    assert len(_artifacts(session, REJECTED)) == 5

    # Pinned counts pass when they match the list, and stop a changed list.
    rc = cli.main(
        [
            "purge",
            str(sdir),
            "--dry-run",
            "--expected-images",
            "1",
            "--expected-files",
            "5",
        ]
    )
    assert rc == 0
    assert "purge dry run" in capsys.readouterr().out
    rc = cli.main(["purge", str(sdir), "--dry-run", "--expected-images", "99"])
    assert rc == 1
    assert "purge images changed" in capsys.readouterr().err
    assert len(_artifacts(session, REJECTED)) == 5

    # No confirmation word: refused, nothing deleted.
    rc = cli.main(["purge", str(sdir)])
    assert rc == 1
    assert "confirmation required" in capsys.readouterr().err
    assert len(_artifacts(session, REJECTED)) == 5

    # Confirmed run deletes and writes the manifest.
    rc = cli.main(["purge", str(sdir), "--confirm", PURGE_CONFIRM, "--json"])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["files"] == 5
    assert Path(result["manifest"]).is_file()
    assert _artifacts(session, REJECTED) == []


# ---------------------------------------------------------------------------
# Review fixes: web delete goes through the purge gates; junk session values
# ---------------------------------------------------------------------------


def test_session_loader_ignores_junk_cooling_off_days(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    yml = session_yaml_path(session.root())
    base = yaml.safe_load(yml.read_text(encoding="utf-8"))

    for junk in ("junk", "[1, 2]", "true", "{}", "''"):
        data = dict(base)
        data["cooling_off_days"] = yaml.safe_load(junk)
        yml.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        loaded = load_session(session.root())  # must not raise
        assert loaded.cooling_off_days is None
        report = hygiene(loaded, cfg=cfg)
        assert report["cooling_off_days"] == 30
        assert report["cooling_off_source"] == "config"
        assert build_status(loaded, cfg=cfg)["hygiene"]["cooling_off_days"] == 30

    # A real number still parses as the per-shoot override.
    data = dict(base)
    data["cooling_off_days"] = 7
    yml.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert load_session(session.root()).cooling_off_days == 7


def _web_post(base: str, path: str, payload: dict) -> tuple[int, dict | str]:
    req = urllib.request.Request(
        base + path,
        method="POST",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
            try:
                return resp.status, json.loads(body)
            except ValueError:
                return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_web_delete_rejected_goes_through_purge_gates(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    qpath = urllib.parse.quote(session.path)
    try:
        # Fresh reject: a preview shows nothing eligible and the reason why.
        preview = json.loads(
            urllib.request.urlopen(f"{base}/api/rejected?path={qpath}", timeout=10)
            .read()
            .decode()
        )
        assert preview["files"] == 0
        assert preview["images"] == 0
        assert preview["cooling_off_days"] == 30
        assert preview["cooling_off_source"] == "config"
        assert preview["waiting"][0]["reason"] == "cooling-off"
        assert preview["rejected"]["files"] == 5

        # The old bypass sent the full rejected count and deleted right away.
        code, body = _web_post(
            base,
            "/api/delete-rejected",
            {"path": session.path, "confirm": "DELETE", "expected_files": 5},
        )
        assert code == 409
        assert "purge files changed" in str(body)
        assert len(_artifacts(session, REJECTED)) == 5

        # Even a matching zero-eligible request deletes nothing and logs nothing.
        code, body = _web_post(
            base,
            "/api/delete-rejected",
            {"path": session.path, "confirm": "DELETE", "expected_files": 0},
        )
        assert code == 200
        assert body["files"] == 0
        assert len(_artifacts(session, REJECTED)) == 5
        assert not list(session.logs_dir().glob("purge-manifest-*"))

        # A missing keeper export blocks the web delete for the whole shoot.
        _age_reject(session, 40)
        keeper_print = session.export_print_dir() / f"{_stem(KEPT)}_print.jpg"
        saved = keeper_print.read_bytes()
        keeper_print.unlink()
        code, body = _web_post(
            base,
            "/api/delete-rejected",
            {"path": session.path, "confirm": "DELETE", "expected_files": 1},
        )
        assert code == 409
        assert "keepers not exported" in str(body)
        assert len(_artifacts(session, REJECTED)) == 5
        keeper_print.write_bytes(saved)

        # Once the cooling-off has passed, the web delete purges via the gate
        # and records the same manifest as the CLI.
        preview = json.loads(
            urllib.request.urlopen(f"{base}/api/rejected?path={qpath}", timeout=10)
            .read()
            .decode()
        )
        assert preview["files"] == 5
        assert preview["images"] == 1
        assert preview["raw"] == 1
        assert preview["derivatives"] == 4
        code, body = _web_post(
            base,
            "/api/delete-rejected",
            {
                "path": session.path,
                "confirm": "DELETE",
                "expected_files": preview["files"],
            },
        )
        assert code == 200
        assert body["files"] == 5
        assert body["raw"] == 1
        assert body["derivatives"] == 4
        assert body["errors"] == []
        assert _artifacts(session, REJECTED) == []
        manifest = json.loads(Path(body["manifest"]).read_text(encoding="utf-8"))
        assert manifest["confirmed"] == PURGE_CONFIRM
        assert manifest["files"] == 5
        assert manifest["nas"]["performed"] is False
        assert manifest["nas"]["targets"] == []
        log_text = (session.logs_dir() / "purge.log").read_text(encoding="utf-8")
        assert "files=5" in log_text
        assert "nas_deleted=0" in log_text
    finally:
        srv.shutdown()
        srv.server_close()
