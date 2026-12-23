"""Rejected-image deletion stays inside the session and preserves the card."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.purge import delete_rejected, rejected_manifest
from domestic_soul_sniper.session import Session


RAW_NAMES = (
    "20261208_120001_X-E3_DSCF1001.RAF",
    "20261208_120002_X-E3_DSCF1002.RAF",
)


def _session(tmp_path: Path) -> Session:
    root = tmp_path / "archive" / "2026" / "2026-12-08-test"
    session = Session(name="test", date="2026-12-08", path=str(root))
    session.ensure_dirs()
    source = tmp_path / "card"
    source.mkdir()
    session.source = str(source)

    for name in RAW_NAMES:
        raw = session.raw_dir() / name
        raw.write_bytes(f"raw {name}".encode())
        (source / name.split("_")[-1]).write_bytes(b"original card bytes")
        proof = session.proof_neutral_dir() / f"{raw.stem}.jpg"
        proof.write_bytes(b"proof")
        graded = session.graded_dir() / f"{raw.stem}.jpg"
        graded.write_bytes(b"graded")
        (session.export_print_dir() / f"{raw.stem}_print.jpg").write_bytes(b"print")
        (session.export_web_dir() / f"{raw.stem}_web.jpg").write_bytes(b"web")
        session.checksums[name] = hashlib.sha256(raw.read_bytes()).hexdigest()

    (session.rejects_dir() / "DSCF1002").touch()
    return session


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        cooling_off_days=30,
    )


def _age_reject(session: Session, days: float = 40) -> None:
    """Backdate the reject marker past the cooling-off period."""
    stamp = time.time() - days * 86400
    os.utime(session.rejects_dir() / "DSCF1002", (stamp, stamp))


def _artifacts(session: Session, stem: str) -> list[Path]:
    directories = (
        session.raw_dir(),
        session.proof_neutral_dir(),
        session.graded_dir(),
        session.export_print_dir(),
        session.export_web_dir(),
    )
    return [p for directory in directories for p in directory.glob(f"*{stem}*")]


def test_manifest_and_delete_rejected_preserve_keepers_and_source(
    tmp_path: Path,
) -> None:
    session = _session(tmp_path)
    source_before = {p.name: p.read_bytes() for p in Path(session.source).iterdir()}

    manifest = rejected_manifest(session)
    _age_reject(session)

    assert manifest == {
        "images": 1,
        "files": 5,
        "bytes": sum(
            p.stat().st_size
            for p in session.root().rglob("*")
            if p.is_file() and "DSCF1002" in p.name
        ),
        "raw": 1,
        "proofs": 1,
        "graded": 1,
        "print": 1,
        "web": 1,
        "derivatives": 4,
    }

    result = delete_rejected(session, cfg=_cfg(tmp_path), expected_files=manifest["files"])

    assert result["files"] == 5
    assert result["raw"] == 1
    assert result["derivatives"] == 4
    assert result["errors"] == []
    assert _artifacts(session, "DSCF1002") == []
    assert len(_artifacts(session, "DSCF1001")) == 5
    assert (session.rejects_dir() / "DSCF1002").is_file()
    assert {p.name: p.read_bytes() for p in Path(session.source).iterdir()} == source_before

    rejected_raw = RAW_NAMES[1]
    assert rejected_raw not in session.checksums
    assert RAW_NAMES[0] in session.checksums
    assert session.counts["raw"] == 1
    assert session.counts["proof_neutral"] == 1
    assert session.counts["graded"] == 1
    assert session.counts["export_print"] == 1
    assert session.counts["export_web"] == 1


def test_delete_rejected_aborts_when_reviewed_count_is_stale(tmp_path: Path) -> None:
    session = _session(tmp_path)

    with pytest.raises(RuntimeError, match="review the dry run again"):
        delete_rejected(session, expected_files=99)

    assert len(_artifacts(session, "DSCF1002")) == 5
    assert not list(session.logs_dir().glob("delete-rejected-*.log"))


def test_unmatched_reject_marker_does_not_expand_deletion(tmp_path: Path) -> None:
    session = _session(tmp_path)
    (session.rejects_dir() / "DSCF9999").touch()

    manifest = rejected_manifest(session)
    _age_reject(session)
    result = delete_rejected(session, cfg=_cfg(tmp_path), expected_files=manifest["files"])

    # The original DSCF1002 rejection is still the only matching image.
    assert manifest["files"] == 5
    assert result["files"] == 5
