"""Targeted regrades from the web UI's independent grade selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.engines import rawtherapee as rt
from domestic_soul_sniper.grade import run_grade
from domestic_soul_sniper.session import Session


def _session(tmp_path: Path) -> Session:
    session = Session(name="grade-selection", date="2026-12-08", path=str(tmp_path))
    session.ensure_dirs()
    for number in (1001, 1002, 1003):
        (session.raw_dir() / f"20261208_12000{number - 1000}_X-E3_DSCF{number}.RAF").write_bytes(
            b"fake RAF"
        )
    return session


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path),
        default_stock="acros",
        tools={"rawtherapee-cli": "/fake/rawtherapee-cli"},
    )


@pytest.fixture()
def fake_rt(monkeypatch: pytest.MonkeyPatch) -> list[list[Path]]:
    calls: list[list[Path]] = []

    def process(**kwargs) -> list[Path]:
        inputs = list(kwargs["inputs"])
        calls.append(inputs)
        output_dir = kwargs["output_dir"]
        output_dir.mkdir(parents=True, exist_ok=True)
        outputs = []
        for raw in inputs:
            output = output_dir / f"{raw.stem}.jpg"
            output.write_bytes(b"graded")
            outputs.append(output)
        return outputs

    monkeypatch.setattr(rt, "process", process)
    return calls


def test_grade_selected_stems_only(
    tmp_path: Path, fake_rt: list[list[Path]]
) -> None:
    session = _session(tmp_path)
    cfg = _cfg(tmp_path)

    run_grade(cfg, session)
    assert session.counts["graded"] == 3
    assert session.counts["grade_targets"] == 3

    run_grade(cfg, session, stock="acros-r", stems=["DSCF1001", "DSCF1003"])

    assert [[raw.stem.rsplit("_", 1)[-1] for raw in call] for call in fake_rt] == [
        ["DSCF1001", "DSCF1002", "DSCF1003"],
        ["DSCF1001", "DSCF1003"],
    ]
    assert session.stock == "acros-r"
    assert session.counts["last_graded"] == 2
    assert session.counts["graded"] == 3
    assert session.counts["grade_targets"] == 3


def test_grade_selection_is_independent_of_cull_picks(
    tmp_path: Path, fake_rt: list[list[Path]]
) -> None:
    session = _session(tmp_path)
    (session.selects_dir() / "DSCF1002").touch()

    run_grade(_cfg(tmp_path), session, stems=["DSCF1001"])

    assert len(fake_rt[0]) == 1
    assert fake_rt[0][0].stem.endswith("DSCF1001")


def test_grade_selection_rejects_unmatched_stem(
    tmp_path: Path, fake_rt: list[list[Path]]
) -> None:
    session = _session(tmp_path)

    with pytest.raises(FileNotFoundError, match="DSCF9999"):
        run_grade(_cfg(tmp_path), session, stems=["DSCF1001", "DSCF9999"])

    assert fake_rt == []
