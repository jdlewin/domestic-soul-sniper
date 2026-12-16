"""Metadata corrections work during proofing and refresh the visible EXIF."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from domestic_soul_sniper import meta, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.meta import run_meta
from domestic_soul_sniper.session import Session


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path),
        default_stock="acros",
        tools={"exiftool": "/fake/exiftool"},
    )


def _proofed_session(tmp_path: Path) -> Session:
    session = Session(name="proofed", date="2027-09-28", path=str(tmp_path / "session"))
    session.ensure_dirs()
    for number in (1001, 1002):
        stem = f"20270928_12000{number - 1000}_X-E3_DSCF{number}"
        (session.raw_dir() / f"{stem}.RAF").write_bytes(b"pristine RAF")
        (session.proof_neutral_dir() / f"{stem}.jpg").write_bytes(b"proof")
    return session


def test_time_shift_tags_all_proofs_without_grades_or_raw_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _proofed_session(tmp_path)
    (session.selects_dir() / "DSCF1001").touch()
    raw_before = {p.name: p.read_bytes() for p in session.list_raws()}
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(meta.subprocess, "run", fake_run)
    run_meta(_cfg(tmp_path), session, time_shift="-3h")

    assert session.time_shift == "-3:00:00"
    assert session.counts["meta_tagged"] == 2
    assert session.stages.meta_applied is True
    assert len(commands) == 1
    command = commands[0]
    assert "-DateTimeOriginal-=3:00:00" in command
    assert "-CreateDate-=3:00:00" in command
    assert "-ModifyDate-=3:00:00" in command
    for proof in session.proof_neutral_dir().glob("*.jpg"):
        assert str(proof) in command
    for raw in session.list_raws():
        assert str(raw) not in command
    assert {p.name: p.read_bytes() for p in session.list_raws()} == raw_before


def test_graded_files_remain_the_priority_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _proofed_session(tmp_path)
    graded = session.graded_dir() / "20270928_120001_X-E3_DSCF1001.jpg"
    graded.write_bytes(b"graded")
    commands = []
    monkeypatch.setattr(
        meta.subprocess,
        "run",
        lambda cmd, **kwargs: commands.append(cmd)
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    run_meta(_cfg(tmp_path), session, time_shift="-3h")

    assert str(graded) in commands[0]
    assert all(str(p) not in commands[0] for p in session.proof_neutral_dir().glob("*.jpg"))


def test_exif_cache_detects_metadata_change_with_preserved_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _proofed_session(tmp_path)
    proof = next(iter(session.proof_neutral_dir().glob("*.jpg")))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        stamp = "2027-09-28 09:00" if len(calls) == 1 else "2027-09-28 06:00"
        return SimpleNamespace(
            stdout=json.dumps([{"SourceFile": str(proof), "DateTimeOriginal": stamp}])
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    web._exif_cache.clear()
    cfg = _cfg(tmp_path)
    first = web._exif_for_view(cfg, session, "proofs", [proof])
    stat = proof.stat()
    time.sleep(0.002)
    proof.write_bytes(b"X")
    os.utime(proof, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    second = web._exif_for_view(cfg, session, "proofs", [proof])

    assert first[proof.name]["dt"] == "2027-09-28 09:00"
    assert second[proof.name]["dt"] == "2027-09-28 06:00"
    assert len(calls) == 2
    web._exif_cache.clear()
