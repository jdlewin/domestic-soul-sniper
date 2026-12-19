"""GSD-311: import-time RAW backup to the canonical NAS tree + eviction gate.

The NAS is stood in with a local folder (``nas_archive_local_root`` or the
``--root`` / ``root=`` argument), so the whole flow runs with no network.  A
second group drives the SSH branch through the same transport stand-in the
GSD-303 tests use (real ``nas_sync.py``, faked ssh/rsync).
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from domestic_soul_sniper import backup, cli, import_card, sessionize, sync
from domestic_soul_sniper.backup import EvictionRefused, evict_local_raws
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import load_session
from domestic_soul_sniper.status import build_status, to_json

REMOTE_ROOT = "/volume1/Photo Archive/domestic-soul-sniper/sessions"
TAGS = {"DateTimeOriginal": "2026:12:18 09:00:00", "Model": "X-E3"}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        import_card,
        "_exiftool_batch",
        lambda paths, exiftool: {str(p): dict(TAGS) for p in paths},
    )


def _card(tmp_path: Path, names: tuple[str, ...] = ("DSCF1001.RAF", "DSCF1002.RAF")) -> Path:
    source = tmp_path / "card"
    source.mkdir(exist_ok=True)
    for name in names:
        (source / name).write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 2048)
    return source


def _cfg(
    tmp_path: Path,
    nas: Path,
    *,
    local_root: bool = True,
    enabled: bool = True,
    host: str = "lewinarchives",
) -> UserConfig:
    return UserConfig(
        creator="t",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={"exiftool": "fake-exiftool"},
        nas_host=host,
        nas_archive_root=REMOTE_ROOT,
        nas_archive_local_root=str(nas) if local_root else "",
        raw_backup_enabled=enabled,
    )


def _import(cfg: UserConfig, source: Path, name: str = "nas-backup"):
    return import_card.import_photos(
        cfg, source, name=name, shoot_date=date(2026, 12, 18), prompt=False
    )


# ---------------------------------------------------------------------------
# Import pushes the RAW set to the canonical tree and verifies it
# ---------------------------------------------------------------------------


def test_import_pushes_raws_to_canonical_nas_tree_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    source = _card(tmp_path)
    card_before = {p.name: _sha(p) for p in source.iterdir()}

    session = _import(cfg, source)
    session = load_session(session.path)

    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    names = sorted(p.name for p in session.raw_dir().glob("*.RAF"))
    assert len(names) == 2
    # Canonical layout mirrors the local raw/ set, file for file.
    assert sorted(p.name for p in nas_raw.iterdir()) == names
    for name in names:
        assert _sha(nas_raw / name) == session.checksums[name]
        assert _sha(nas_raw / name) == _sha(session.raw_dir() / name)

    # Two copies, two places: the local copies are untouched.
    assert sorted(p.name for p in session.raw_dir().glob("*.RAF")) == names

    block = session.raw_backup
    assert block["status"] == "verified"
    assert block["verified"] is True
    assert block["backed_up_at"]
    assert block["local"] == "raw"
    assert block["nas_relative"] == "2026/2026-12-18-nas-backup/raw"
    assert Path(block["nas"]) == nas_raw.resolve()
    assert block["files"] == 2
    assert block["error"] is None

    # Only the new canonical session tree was written under the NAS root.
    written = sorted(
        str(p.relative_to(nas)) for p in nas.rglob("*") if p.is_file()
    )
    assert written == [f"2026/2026-12-18-nas-backup/raw/{name}" for name in names]
    # The card is a read-only source.
    assert {p.name: _sha(p) for p in source.iterdir()} == card_before

    status = build_status(session)
    assert status["raw_backed_up"] is True
    assert status["raw_locations"]["nas_relative"] == "2026/2026-12-18-nas-backup/raw"
    assert status["raw_locations"]["local"] == str(session.raw_dir())
    assert status["raw_backup"]["status"] == "verified"
    assert status["raw_backup"]["pending"] is False
    assert '"raw_backed_up": true' in to_json(status)
    assert "verified" in (session.logs_dir() / "raw-backup.log").read_text()


def test_second_backup_run_skips_and_dry_run_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    session = load_session(_import(cfg, _card(tmp_path)).path)

    calls: list[tuple[str, ...]] = []
    real_rsync = backup._rsync

    def spy(src: str, dest: str, *, extra=()) -> None:
        calls.append(tuple(extra))
        real_rsync(src, dest, extra=extra)

    monkeypatch.setattr(backup, "_rsync", spy)

    # Steady state: files already match, so nothing moves and nothing is re-read.
    second = backup.backup_raws(session, cfg=cfg)
    assert second["ok"] is True
    assert second["status"] == "verified"
    assert second["pushed"] == []
    assert second["skipped"] == 2
    assert second["verified"] == 2
    assert calls == []

    # Dry run against an empty tree: plans the two files, writes nothing.
    dry_root = tmp_path / "nas-dry"
    before_yaml = (session.root() / "session.yaml").read_text()
    dry = backup.backup_raws(session, cfg=cfg, root=dry_root, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["ok"] is True
    assert sorted(dry["pushed"]) == [
        f"raw/{p.name}" for p in sorted(session.raw_dir().glob("*.RAF"))
    ]
    assert not dry_root.exists()
    assert (session.root() / "session.yaml").read_text() == before_yaml


def test_push_goes_one_resumable_rsync_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    calls: list[tuple[str, str, tuple[str, ...]]] = []
    real_rsync = backup._rsync

    def spy(src: str, dest: str, *, extra=()) -> None:
        calls.append((str(src), str(dest), tuple(extra)))
        real_rsync(src, dest, extra=extra)

    monkeypatch.setattr(backup, "_rsync", spy)
    _import(cfg, _card(tmp_path))

    assert len(calls) == 2
    # One transfer per RAW file (resumable per file), with --partial kept.
    assert all(Path(src).suffix == ".RAF" for src, _, _ in calls)
    assert all("--partial" in flags for _, _, flags in calls)


# ---------------------------------------------------------------------------
# Verification failure: loud, local copies left alone, no eviction
# ---------------------------------------------------------------------------


def test_nas_mismatch_fails_loudly_and_leaves_local_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    real_rsync = backup._rsync

    def corrupting(src: str, dest: str, *, extra=()) -> None:
        real_rsync(src, dest, extra=extra)
        if str(dest).endswith("DSCF1002.RAF"):
            Path(dest).write_bytes(b"corrupted in flight")

    monkeypatch.setattr(backup, "_rsync", corrupting)
    session = load_session(_import(cfg, _card(tmp_path)).path)

    assert session.raw_backup["status"] == "failed"
    assert session.raw_backup["verified"] is False
    assert "mismatch" in session.raw_backup["error"]
    # Local RAW copies are untouched by a failed backup.
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2
    log = (session.logs_dir() / "raw-backup.log").read_text()
    assert "FAILED" in log and "mismatch" in log
    status = build_status(session)
    assert status["raw_backed_up"] is False
    assert status["raw_backup"]["status"] == "failed"
    assert status["raw_backup"]["error"]

    with pytest.raises(EvictionRefused, match="no verified NAS backup"):
        evict_local_raws(session, cfg=cfg)
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2
    assert not (session.logs_dir() / "eviction.log").exists()


# ---------------------------------------------------------------------------
# Offline: pending at import, cleared by a later `photo sync push`
# ---------------------------------------------------------------------------


def test_nas_down_import_is_pending_and_a_later_push_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    monkeypatch.setattr(
        backup,
        "_probe_host",
        lambda host, **kw: "ssh: connect to host lewinarchives: Operation timed out",
    )
    cfg = _cfg(tmp_path, tmp_path / "nas", local_root=False)
    session = load_session(_import(cfg, _card(tmp_path)).path)

    # The import itself succeeded locally: local RAWs are there.
    assert session.stages.imported is True
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2

    # The backup is visibly pending, never silently dropped.
    assert session.raw_backup["status"] == "pending"
    assert session.raw_backup["verified"] is False
    assert "unreachable" in session.raw_backup["error"].lower()
    status = build_status(session)
    assert status["raw_backed_up"] is False
    assert status["raw_backup"]["pending"] is True
    assert status["raw_locations"]["nas_relative"] == "2026/2026-12-18-nas-backup/raw"
    assert "pending" in (session.logs_dir() / "raw-backup.log").read_text()

    # Eviction is refused while the backup is pending.
    with pytest.raises(EvictionRefused, match="no verified NAS backup"):
        evict_local_raws(session, cfg=cfg)
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2
    assert not (session.logs_dir() / "eviction.log").exists()

    # A later push finishes the backup with the same verification.
    nas = tmp_path / "nas"
    result = sync.sync_session(session, mode="push", root=nas, cfg=cfg)
    assert result["ok"] is True, result["errors"]
    assert result["raw_backup"]["status"] == "verified"
    assert result["raw_backup"]["verified"] == 2

    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    local_names = sorted(p.name for p in (Path(session.path) / "raw").glob("*.RAF"))
    assert sorted(p.name for p in nas_raw.iterdir()) == local_names
    for path in nas_raw.iterdir():
        assert _sha(path) == session.checksums[path.name]

    reloaded = load_session(session.path)
    assert reloaded.raw_backup["status"] == "verified"
    assert reloaded.raw_backup["verified"] is True
    assert reloaded.raw_backup["backed_up_at"]
    status = build_status(reloaded)
    assert status["raw_backed_up"] is True
    assert status["raw_backup"]["pending"] is False


# ---------------------------------------------------------------------------
# Eviction gate: refused before verification, allowed and logged after
# ---------------------------------------------------------------------------


def test_eviction_refused_pre_verification_and_allowed_post_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    session = load_session(_import(cfg, _card(tmp_path)).path)
    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    before = {p.name: _sha(p) for p in nas_raw.iterdir()}

    # A session with no backup record is refused outright.
    fresh = load_session(session.path)
    saved_block = dict(fresh.raw_backup)
    fresh.raw_backup = {}
    from domestic_soul_sniper.session import save_session

    save_session(fresh)
    with pytest.raises(EvictionRefused, match="no verified NAS backup"):
        evict_local_raws(load_session(session.path), cfg=cfg)
    restored = load_session(session.path)
    restored.raw_backup = saved_block
    save_session(restored)

    session = load_session(session.path)
    # Dry run reports what would go and removes nothing / logs nothing.
    dry = evict_local_raws(session, cfg=cfg, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["files"] == 2
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2
    assert not (session.logs_dir() / "eviction.log").exists()

    result = evict_local_raws(session, cfg=cfg)
    assert result["ok"] is True
    assert result["files"] == 2
    assert list(session.raw_dir().glob("*.RAF")) == []
    # The NAS copy is never touched by eviction.
    assert {p.name: _sha(p) for p in nas_raw.iterdir()} == before

    log = (session.logs_dir() / "eviction.log").read_text()
    assert "evict    raw/" in log
    assert "evicted=2" in log

    reloaded = load_session(session.path)
    assert reloaded.raw_backup["verified"] is True
    assert reloaded.raw_backup["local_evicted"]["files"] == 2
    assert reloaded.counts["raw"] == 0

    # Frame resolution now accepts the verified NAS location.
    locs = reloaded.frame_locations()
    assert len(locs) == 2
    assert all(entry["local"] is None and entry["prefer"] == "nas" for entry in locs.values())
    assert all(Path(entry["nas"]).is_file() for entry in locs.values())
    stem = min(locs)
    assert reloaded.frame_raw_source(stem)["prefer"] == "nas"
    # A bare camera stem resolves to the renamed frame too.
    orig = stem.split("_")[-1]
    assert reloaded.frame_raw_source(orig)["prefer"] == "nas"


def test_eviction_refused_when_nas_copy_is_missing_changed_or_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    cfg = _cfg(tmp_path, nas)
    session = load_session(_import(cfg, _card(tmp_path)).path)
    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    victim = min(nas_raw.iterdir())

    # The verified flag alone is not enough: the gate re-hashes the NAS copy.
    victim.write_bytes(b"changed on the nas")
    with pytest.raises(EvictionRefused, match="does not match the recorded checksum"):
        evict_local_raws(session, cfg=cfg)
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2

    victim.unlink()
    with pytest.raises(EvictionRefused, match="missing on the NAS"):
        evict_local_raws(session, cfg=cfg)
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2
    assert not (session.logs_dir() / "eviction.log").exists()

    # Unreachable NAS: cannot confirm the copy, so no eviction either.
    monkeypatch.setattr(
        backup, "_probe_host", lambda host, **kw: "ssh: Operation timed out"
    )
    remote_cfg = _cfg(tmp_path, nas, local_root=False)
    with pytest.raises(EvictionRefused, match="NAS unreachable"):
        evict_local_raws(session, cfg=remote_cfg)
    assert len(list(session.raw_dir().glob("*.RAF"))) == 2


# ---------------------------------------------------------------------------
# Both import paths: legacy import and sessionizer copied mode
# ---------------------------------------------------------------------------


def test_sessionizer_copied_sessions_are_backed_up_referenced_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    parent = tmp_path / "cardfolder"
    parent.mkdir()
    for name in ("DSCF7001.RAF", "DSCF7002.RAF", "DSCF7003.RAF", "DSCF7004.RAF"):
        (parent / name).write_bytes(b"raf-" + name.encode() + b"-" + b"x" * 1024)
    cfg = _cfg(tmp_path, tmp_path / "nas")

    [copied] = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 1, "name": "Alpha"}], mode="copied"
    )
    copied = load_session(copied.path)
    nas_raw = tmp_path / "nas" / "2026" / "2026-12-18-alpha" / "raw"
    assert copied.raw_backup["status"] == "verified"
    assert copied.raw_backup["verified"] is True
    assert sorted(p.name for p in nas_raw.iterdir()) == sorted(
        p.name for p in copied.raw_dir().glob("*.RAF")
    )
    for path in nas_raw.iterdir():
        assert _sha(path) == copied.checksums[path.name]

    # Backlog (referenced) sessions copy nothing, so there is nothing to back up.
    [ref] = sessionize.create_sessions(
        cfg, parent, [{"start": 2, "end": 3, "name": "Backlog"}], mode="referenced"
    )
    ref = load_session(ref.path)
    assert ref.source_mode == "referenced"
    assert ref.raw_backup == {}
    assert not (tmp_path / "nas" / "2026" / "2026-12-18-backlog").exists()
    assert build_status(ref)["raw_backed_up"] is False


# ---------------------------------------------------------------------------
# SSH + rsync transport (the real NAS path), through the GSD-303 stand-in
# ---------------------------------------------------------------------------


def _nas_stand_in(monkeypatch: pytest.MonkeyPatch, nas: Path, host: str = "nas-test"):
    calls: list[list[str]] = []

    def _local(raw: str) -> Path:
        if raw.startswith(REMOTE_ROOT):
            return nas / raw[len(REMOTE_ROOT) :].lstrip("/")
        return Path(raw)

    def fake_ssh(
        host_: str, command: str, *, check: bool = True, input_text=None, timeout=None
    ):
        calls.append(["ssh", host_, command])
        parts = shlex.split(command)
        if parts[:2] == ["python3", "-"]:
            proc = subprocess.run(
                [sys.executable, "-", str(_local(parts[2])), *parts[3:]],
                input=input_text,
                capture_output=True,
                text=True,
                check=False,
            )
        elif parts[:2] == ["mkdir", "-p"]:
            for raw in parts[2:]:
                _local(raw).mkdir(parents=True, exist_ok=True)
            proc = subprocess.CompletedProcess(command, 0, "", "")
        elif parts[:1] == ["true"]:
            proc = subprocess.CompletedProcess(command, 0, "", "")
        else:
            raise AssertionError(f"unexpected remote command: {command}")
        if check and proc.returncode != 0:
            raise RuntimeError(f"ssh {host_}: {command} failed: {proc.stderr}")
        return proc

    def fake_rsync(src: str, dest: str, *, extra=()) -> None:
        calls.append(["rsync", src, dest, *extra])
        assert dest.startswith(f"{host}:"), dest
        target = _local(dest.split(":", 1)[1])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(src), target)

    monkeypatch.setattr(sync, "_ssh_run", fake_ssh)
    monkeypatch.setattr(backup, "_rsync", fake_rsync)
    monkeypatch.setattr(backup, "_probe_host", lambda host_, **kw: None)
    return calls


def test_remote_backup_goes_over_ssh_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    calls = _nas_stand_in(monkeypatch, nas)
    cfg = _cfg(tmp_path, nas, local_root=False, host="nas-test")

    session = load_session(_import(cfg, _card(tmp_path)).path)
    assert session.raw_backup["status"] == "verified"
    assert session.raw_backup["host"] == "nas-test"
    assert session.raw_backup["nas_relative"] == "2026/2026-12-18-nas-backup/raw"
    assert session.raw_backup["nas"].startswith(f"nas-test:{REMOTE_ROOT}/2026/")

    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    assert sorted(p.name for p in nas_raw.iterdir()) == sorted(
        p.name for p in session.raw_dir().glob("*.RAF")
    )
    for path in nas_raw.iterdir():
        assert _sha(path) == session.checksums[path.name]

    assert any(c[0] == "ssh" for c in calls)
    assert any(c[0] == "rsync" and c[2].startswith("nas-test:") for c in calls)
    # Every pushed RAW is verified by hashing the far side.
    assert any(c[0] == "ssh" and "--hash" in c[2] for c in calls)


def test_two_runs_in_a_row_move_nothing_over_the_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two backup runs in a row after an import send no bytes and touch nothing."""
    _fake_exiftool(monkeypatch)
    nas = tmp_path / "nas"
    calls = _nas_stand_in(monkeypatch, nas)
    cfg = _cfg(tmp_path, nas, local_root=False, host="nas-test")

    session = load_session(_import(cfg, _card(tmp_path)).path)
    nas_raw = nas / "2026" / "2026-12-18-nas-backup" / "raw"
    before = {
        p.name: (p.stat().st_mtime_ns, p.stat().st_size, _sha(p))
        for p in nas_raw.iterdir()
    }

    for run in (1, 2):
        calls.clear()
        result = backup.backup_raws(session, cfg=cfg)
        assert result["ok"] is True, result
        assert result["status"] == "verified"
        assert result["pushed"] == [], f"run {run} pushed files"
        assert result["skipped"] == 2
        # Nothing was sent: no rsync at all, and no far-side hash of the
        # skipped files (they already match the manifest).
        assert [c for c in calls if c[0] == "rsync"] == [], f"run {run} copied files"
        assert not any(c[0] == "ssh" and "--hash" in c[2] for c in calls), run
        after = {
            p.name: (p.stat().st_mtime_ns, p.stat().st_size, _sha(p))
            for p in nas_raw.iterdir()
        }
        assert after == before, f"run {run} changed the NAS copy"


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_import_status_and_evict_wire_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_exiftool(monkeypatch)
    cfg = _cfg(tmp_path, tmp_path / "nas")
    monkeypatch.setattr(cli, "require_config", lambda: cfg)
    source = _card(tmp_path)

    rc = cli.main(["import", str(source), "--name", "cli-shot", "--date", "2026-12-18", "--yes"])
    assert rc == 0
    assert "raw backup: verified" in capsys.readouterr().out

    sdir = tmp_path / "archive" / "2026" / "2026-12-18-cli-shot"
    rc = cli.main(["status", str(sdir), "--json"])
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["raw_backed_up"] is True
    assert status["raw_locations"]["nas_relative"] == "2026/2026-12-18-cli-shot/raw"

    rc = cli.main(["evict", str(sdir), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["files"] == 2
    assert list((sdir / "raw").glob("*.RAF")) == []
    assert (sdir / "logs" / "eviction.log").is_file()


def test_cli_pending_import_warns_and_evict_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_exiftool(monkeypatch)
    monkeypatch.setattr(backup, "_probe_host", lambda host, **kw: "Operation timed out")
    cfg = _cfg(tmp_path, tmp_path / "nas", local_root=False)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)
    source = _card(tmp_path)

    rc = cli.main(
        ["import", str(source), "--name", "offline-shot", "--date", "2026-12-18", "--yes"]
    )
    assert rc == 0
    assert "PENDING" in capsys.readouterr().err

    sdir = tmp_path / "archive" / "2026" / "2026-12-18-offline-shot"
    rc = cli.main(["evict", str(sdir)])
    assert rc == 1
    assert "refusing to evict" in capsys.readouterr().err
    assert len(list((sdir / "raw").glob("*.RAF"))) == 2


def test_readme_documents_the_two_copy_invariant() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert "two copies in two places" in readme.lower()
    assert "raw-backup" in readme or "Import-time RAW backup" in readme
