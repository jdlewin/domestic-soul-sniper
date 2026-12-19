"""The web worker imports once, then handles proofs as a separate job."""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path

import pytest

from domestic_soul_sniper import import_card, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import Session, save_session


def test_import_worker_uses_daily_inbox_and_defers_proofs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "card"
    source.mkdir()
    session_path = tmp_path / "archive" / "2026" / "2026-12-10-card-inbox"
    imported = Session(name="card-inbox", date="2026-12-10", path=str(session_path))
    imported.counts = {"imported_copied": 7, "imported_skipped": 2}
    import_args = {}
    proof_args = {}
    proof_finished = threading.Event()

    def fake_import(cfg, source, **kwargs):
        import_args.update(kwargs)
        return imported

    def fake_proof_job(cfg, path, op, extra):
        proof_args.update(
            path=path,
            op=op,
            offload_state=web._jobs[str(source)]["state"],
        )
        web._jobs[path] = {"state": "done", "op": op, "log": "proofs=9"}
        proof_finished.set()

    monkeypatch.setattr(import_card, "import_photos", fake_import)
    monkeypatch.setattr(web, "_do_job", fake_proof_job)
    cfg = UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={},
        raw_backup_enabled=False,
    )

    web._do_import_job(cfg, str(source), str(source), None, None, None)

    assert proof_finished.wait(2)
    assert import_args["name"] == "card-inbox"
    assert import_args["shoot_date"] == date.today()
    assert import_args["prompt"] is False
    assert "only_basenames" not in import_args
    assert proof_args == {
        "path": str(session_path),
        "op": "proof",
        "offload_state": "done",
    }
    assert web._jobs[str(source)]["state"] == "done"
    assert web._jobs[str(source)]["session"] == str(session_path)
    assert "card can be unmounted" in web._jobs[str(source)]["log"]


def test_daily_inbox_reimport_preserves_existing_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "card"
    source.mkdir()
    for name in ("DSCF1001.RAF", "DSCF1002.RAF"):
        (source / name).write_bytes(f"bytes {name}".encode())
    monkeypatch.setattr(
        import_card,
        "_exiftool_batch",
        lambda paths, exiftool: {
            str(p): {"DateTimeOriginal": "2026:12:10 08:00:00", "Model": "X-E3"}
            for p in paths
        },
    )
    cfg = UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={"exiftool": "fake-exiftool"},
        raw_backup_enabled=False,
    )

    first = import_card.import_photos(
        cfg, source, name="card-inbox", shoot_date=date(2026, 12, 10), prompt=False
    )
    first.keywords = ["family"]
    first.stock = "acros-r"
    first.counts["graded"] = 2
    first.stages.graded = True
    first_checksums = dict(first.checksums)
    save_session(first)

    second = import_card.import_photos(
        cfg, source, name="card-inbox", shoot_date=date(2026, 12, 10), prompt=False
    )

    assert second.path == first.path
    assert second.keywords == ["family"]
    assert second.stock == "acros-r"
    assert second.counts["graded"] == 2
    assert second.stages.graded is True
    assert second.checksums == first_checksums
    assert second.counts["raw"] == 2
    assert second.counts["imported_copied"] == 0
    assert second.counts["imported_skipped"] == 2
