"""GSD-332: the acceptance check script for the skateboard run.

Synthetic sessions only.  A full session is built by hand (3 frames: 1 kept,
2 rejected), the real purge code is run on it, and every stage check must
pass.  Then one thing is broken per test and the matching check must fail.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import acceptance, cli
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.purge import PURGE_CONFIRM, purge_rejected_masters
from domestic_soul_sniper.session import Session, load_session, save_session

STEMS = (
    "20261223_101500_X-E3_DSCF2001",
    "20261223_101900_X-E3_DSCF2002",
    "20261223_102400_X-E3_DSCF2003",
)
KEPT = STEMS[0]
REJECTED = STEMS[1:]
NAS_DIR = "/volume1/Photo Archive/domestic-soul-sniper/sessions/2026/2026-12-23-kids"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        archive_root=str(tmp_path),
        default_stock="acros",
        color_stock="pro-neg-hi",
        cooling_off_days=0,
        raw_backup_enabled=False,
    )


def _session(tmp_path: Path) -> Session:
    root = tmp_path / "2026" / "2026-12-23-kids"
    session = Session(
        name="kids",
        date="2026-12-23",
        path=str(root),
        stock="acros",
        color_stock="pro-neg-hi",
        keywords=["skateboard", "park"],
        gps="35.994,-78.899",
        strip_gps=True,
        original_first_dt="2026-12-23T10:15:00",
        corrected_first_dt="2026-12-23T10:15:00",
    )
    session.ensure_dirs()
    session.counts = {"raw": len(STEMS)}
    session.stages.imported = True
    session.stages.proofed = True
    session.stages.graded = True
    session.stages.meta_applied = True
    session.stages.exported = True

    checksums: dict[str, str] = {}
    for index, stem in enumerate(STEMS):
        raw_bytes = f"raw-{index}".encode()
        (session.raw_dir() / f"{stem}.RAF").write_bytes(raw_bytes)
        checksums[f"{stem}.RAF"] = _sha(raw_bytes)
        # Proofs exist for every frame, then get deleted with the rejects.
        (session.proof_neutral_dir() / f"{stem}.jpg").write_bytes(b"proof")

    session.checksums = checksums
    session.raw_backup = {
        "status": "verified",
        "verified": True,
        "nas": NAS_DIR,
        "files": len(STEMS),
        "verified_files": len(STEMS),
        "backed_up_at": "2026-12-23T10:30:00",
    }

    (session.selects_dir() / KEPT).write_text("keep\n", encoding="utf-8")
    for stem in REJECTED:
        (session.rejects_dir() / stem).write_text("reject\n", encoding="utf-8")

    for variant in ("mono", "color"):
        for folder in (
            session.graded_variant_dir(variant),
            session.export_print_variant_dir(variant),
            session.export_web_variant_dir(variant),
        ):
            folder.mkdir(parents=True, exist_ok=True)
        (session.graded_variant_dir(variant) / f"{KEPT}.jpg").write_bytes(b"graded")
        (session.export_print_variant_dir(variant) / f"{KEPT}_print.jpg").write_bytes(
            b"print"
        )
        (session.export_web_variant_dir(variant) / f"{KEPT}_web.jpg").write_bytes(
            b"web"
        )
    (session.logs_dir() / "export-strip.log").write_text("stripped\n", encoding="utf-8")

    manifest = {
        f"export/print/mono/{KEPT}_print.jpg": {"size": 5},
        f"export/print/color/{KEPT}_print.jpg": {"size": 5},
        f"export/web/mono/{KEPT}_web.jpg": {"size": 3},
        f"export/web/color/{KEPT}_web.jpg": {"size": 3},
        f"selects/{KEPT}": {"size": 5},
    }
    for stem in REJECTED:
        manifest[f"rejects/{stem}"] = {"size": 7}
    session.sync = {
        "host": "lewinarchives",
        "remote_root": "/volume1/Photo Archive/domestic-soul-sniper/sessions",
        "remote_path": NAS_DIR,
        "last_sync": "2026-12-23T12:00:00",
        "last_direction": "push",
        "last_result": {
            "pushed": len(manifest),
            "pulled": 0,
            "skipped": 0,
            "conflicts": [],
            "errors": [],
            "verified": 4,
        },
        "manifest": manifest,
    }
    save_session(session)
    return session


def _finished(tmp_path: Path, cfg: UserConfig) -> Session:
    """A whole run: the session above after its first real purge."""
    session = _session(tmp_path)
    purge_rejected_masters(session, cfg=cfg, confirm=PURGE_CONFIRM)
    return load_session(session.root())


def _checks(report: dict, stage: int) -> dict[str, dict]:
    row = report["sessions"][0]["stages"][str(stage)]
    return {check["id"]: check for check in row["checks"]}


def test_full_run_passes_every_stage(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _finished(tmp_path, cfg)

    report = acceptance.check_sessions([session], cfg=cfg)

    assert report["stage"] == [1, 2, 3, 4, 5, 6, 7]
    assert report["ok"] is True
    assert report["sessions"][0]["ok"] is True
    totals = report["totals"]
    assert totals["kept"] == 1
    assert totals["rejected"] == 0  # purged frames are gone
    assert totals["undecided"] == 0
    assert totals["graded_mono"] == 1
    assert totals["graded_color"] == 1
    assert totals["export_files"] == 4

    purge_checks = _checks(report, 7)
    assert purge_checks["purge executed"]["ok"] is True
    assert purge_checks["rejects gone"]["ok"] is True
    assert purge_checks["keepers intact"]["ok"] is True
    assert "bytes_freed=" in purge_checks["purge executed"]["detail"]

    human = acceptance.format_human(report)
    assert "RESULT: PASS" in human
    assert "stage 7 purge: PASS" in human


def test_purge_not_run_yet_fails_stage_7(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)

    report = acceptance.check_sessions([session], stage=7, cfg=cfg)

    assert report["ok"] is False
    checks = _checks(report, 7)
    assert checks["gate clear"]["ok"] is True
    assert checks["purge executed"]["ok"] is False
    assert checks["rejects gone"]["ok"] is False
    assert "eligible images=2" in checks["dry-run manifest for the owner"]["detail"]


def test_undecided_frame_fails_cull(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    # Un-mark the second frame: it becomes undecided.
    (session.rejects_dir() / REJECTED[0]).unlink()

    report = acceptance.check_sessions([session], stage=2, cfg=cfg)

    assert report["ok"] is False
    checks = _checks(report, 2)
    assert checks["no undecided frames"]["ok"] is False
    assert "undecided=1" in checks["no undecided frames"]["detail"]
    assert checks["selects match kept"]["ok"] is True


def test_missing_proof_fails_cull(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    (session.proof_neutral_dir() / f"{REJECTED[1]}.jpg").unlink()

    report = acceptance.check_sessions([session], stage=2, cfg=cfg)

    checks = _checks(report, 2)
    assert checks["proofs for every frame"]["ok"] is False
    assert "2 proof file(s) for 3 frame(s)" in checks["proofs for every frame"]["detail"]


def test_missing_color_grade_fails_grade(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    (session.graded_variant_dir("color") / f"{KEPT}.jpg").unlink()

    report = acceptance.check_sessions([session], stage=3, cfg=cfg)

    checks = _checks(report, 3)
    assert checks["color stock set"]["ok"] is True
    assert checks["graded mono"]["ok"] is True
    assert checks["graded color"]["ok"] is False
    assert "1 missing" in checks["graded color"]["detail"]


def test_session_without_color_stock_fails_grade(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    session.color_stock = None
    save_session(session)

    report = acceptance.check_sessions([session], stage=3, cfg=cfg)

    checks = _checks(report, 3)
    assert checks["color stock set"]["ok"] is False
    assert checks["graded color"]["ok"] is False


def test_missing_export_file_fails_export(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    (session.export_web_variant_dir("color") / f"{KEPT}_web.jpg").unlink()

    report = acceptance.check_sessions([session], stage=5, cfg=cfg)

    checks = _checks(report, 5)
    assert checks["export web color"]["ok"] is False
    assert checks["four files per kept frame"]["ok"] is False
    assert "3 export file(s), expected 4" in checks["four files per kept frame"]["detail"]


def test_missing_strip_log_fails_export(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    (session.logs_dir() / "export-strip.log").unlink()

    report = acceptance.check_sessions([session], stage=5, cfg=cfg)

    checks = _checks(report, 5)
    assert checks["sensitive data stripped"]["ok"] is False


def test_web_fullres_fallback_fails_export(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    session.counts["export_web_fullres_fallback"] = 1

    report = acceptance.check_sessions([session], stage=5, cfg=cfg)

    assert _checks(report, 5)["web exports really resized"]["ok"] is False


def test_unverified_nas_backup_fails_import(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    session.raw_backup = {"status": "pending", "verified": False, "files": 0}

    report = acceptance.check_sessions([session], stage=1, cfg=cfg)

    checks = _checks(report, 1)
    assert checks["local copies"]["ok"] is True
    assert checks["sha256 checksums"]["ok"] is True
    assert checks["NAS raw tree verified"]["ok"] is False


def test_changed_original_fails_meta(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    (session.raw_dir() / f"{KEPT}.RAF").write_bytes(b"edited-after-import")

    report = acceptance.check_sessions([session], stage=4, cfg=cfg)

    checks = _checks(report, 4)
    assert checks["originals untouched"]["ok"] is False
    assert "1 changed" in checks["originals untouched"]["detail"]
    assert checks["meta applied"]["ok"] is True


def test_sync_not_pushed_fails_distribution(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    session.sync = {}

    report = acceptance.check_sessions([session], stage=6, cfg=cfg)

    checks = _checks(report, 6)
    assert checks["pushed to the NAS"]["ok"] is False
    assert checks["finished files in sync manifest"]["ok"] is False
    assert checks["catalog snapshot"]["ok"] is None  # information only


def test_card_count_check(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _finished(tmp_path, cfg)
    card = tmp_path / "card"
    card.mkdir()
    for stem in STEMS[:1]:
        (card / f"{stem}.RAF").write_bytes(b"x")

    ok_report = acceptance.check_sessions([session], stage=1, cfg=cfg, card=card)
    assert ok_report["card"] == {"rafs": 1, "session_raws": 1, "ok": True}
    assert ok_report["ok"] is True

    for stem in REJECTED:
        (card / f"{stem}.RAF").write_bytes(b"x")
    bad_report = acceptance.check_sessions([session], stage=1, cfg=cfg, card=card)
    assert bad_report["card"]["rafs"] == 3
    assert bad_report["card"]["ok"] is False
    assert bad_report["ok"] is False


def test_card_folder_missing_raises(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _finished(tmp_path, cfg)
    with pytest.raises(NotADirectoryError):
        acceptance.check_sessions(
            [session], stage=1, cfg=cfg, card=tmp_path / "no-card"
        )


def test_parse_stage() -> None:
    assert acceptance.parse_stage("all") == [1, 2, 3, 4, 5, 6, 7]
    assert acceptance.parse_stage(None) == [1, 2, 3, 4, 5, 6, 7]
    assert acceptance.parse_stage(3) == [3]
    assert acceptance.parse_stage("5,3") == [3, 5]
    with pytest.raises(ValueError):
        acceptance.parse_stage("9")
    with pytest.raises(ValueError):
        acceptance.parse_stage("grade")


def test_two_sessions_must_both_pass(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    good = _finished(tmp_path, cfg)
    other_root = tmp_path / "2026" / "2026-12-23-other"
    other = Session(name="other", date="2026-12-23", path=str(other_root))
    other.ensure_dirs()
    save_session(other)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)

    report = acceptance.check_sessions([good, other], stage=2, cfg=cfg)

    assert report["ok"] is False
    assert [row["ok"] for row in report["sessions"]] == [True, False]


def test_cli_prints_pass_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    session = _finished(tmp_path, cfg)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)

    rc = cli.main(["acceptance", str(session.root())])
    assert rc == 0
    out = capsys.readouterr().out
    assert "RESULT: PASS" in out

    rc = cli.main(["acceptance", str(session.root()), "--stage", "3", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert list(payload["sessions"][0]["stages"]) == ["3"]


def test_cli_returns_1_on_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)  # purge not run yet
    monkeypatch.setattr(cli, "require_config", lambda: cfg)

    rc = cli.main(["acceptance", str(session.root()), "--stage", "7"])

    assert rc == 1
    out = capsys.readouterr().out
    assert "RESULT: FAIL" in out
    assert "FAIL purge executed" in out


def test_cli_rejects_bad_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path)
    session = _finished(tmp_path, cfg)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)

    rc = cli.main(["acceptance", str(session.root()), "--stage", "9"])

    assert rc == 1
    assert "unknown stage" in capsys.readouterr().err


def test_counts_read_real_files_not_session_yaml(tmp_path: Path) -> None:
    """A stale count in session.yaml cannot make a short folder pass."""
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    session.counts["raw"] = len(STEMS)
    save_session(session)
    (session.raw_dir() / f"{REJECTED[1]}.RAF").unlink()

    report = acceptance.check_sessions([session], stage=1, cfg=cfg)

    checks = _checks(report, 1)
    assert checks["local copies"]["ok"] is False
    assert "2 RAW file(s) in raw/, session.yaml says 3" in checks["local copies"]["detail"]


def test_report_has_no_datetime_dependency(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    fixed = datetime(2026, 12, 24, 12, 0, 0).timestamp()
    report = acceptance.check_sessions([session], stage=7, cfg=cfg, now=fixed)
    detail = _checks(report, 7)["dry-run manifest for the owner"]["detail"]
    assert "cooling_off=0d" in detail
