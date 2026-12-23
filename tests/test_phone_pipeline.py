"""HEIC phone photos: import, sips proof, colour-only grade, export (GSD-87)."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

from domestic_soul_sniper import export, grade, import_card, proof
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import Session


def _fake_sips(tmp_path: Path) -> str:
    script = tmp_path / "fake-sips"
    script.write_text(
        f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if "-g" in args:
    print("  pixelWidth: 4000")
    print("  pixelHeight: 3000")
    raise SystemExit(0)
out = args[args.index("--out") + 1]
src = args[args.index("--out") - 1]
shutil.copyfile(src, out)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def _fake_magick(tmp_path: Path) -> str:
    script = tmp_path / "fake-magick"
    script.write_text(
        f"""#!{sys.executable}
import shutil, sys
shutil.copyfile(sys.argv[1], sys.argv[-1])
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def _cfg(tmp_path: Path, **tools: str) -> UserConfig:
    return UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools=dict(tools),
        raw_backup_enabled=False,
    )


def test_import_copies_heic_phone_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "phone"
    source.mkdir()
    (source / "IMG_0001.HEIC").write_bytes(b"heic one")
    (source / "IMG_0002.heic").write_bytes(b"heic two")
    monkeypatch.setattr(
        import_card,
        "_exiftool_batch",
        lambda paths, exiftool: {
            str(p): {"DateTimeOriginal": "2026:12:22 09:00:00", "Model": "iPhone 15 Pro"}
            for p in paths
        },
    )

    session = import_card.import_photos(
        _cfg(tmp_path, exiftool="fake-exiftool"),
        source,
        name="phone",
        shoot_date=date(2026, 12, 22),
        prompt=False,
    )

    names = [p.name for p in session.list_raws()]
    assert names == [
        "20261222_090000_iPhone-15-Pro_IMG_0001.HEIC",
        "20261222_090000_iPhone-15-Pro_IMG_0002.HEIC",
    ]
    assert session.counts["raw"] == 2
    assert session.counts["imported_copied"] == 2


def test_proof_uses_sips_for_heic(tmp_path: Path) -> None:
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    session.ensure_dirs()
    raw = session.raw_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001.HEIC"
    raw.write_bytes(b"heic bytes")
    cfg = _cfg(tmp_path, sips=_fake_sips(tmp_path), exiftool="")

    proof.run_proof(cfg, session, use_rt_fallback=False)

    out = session.proof_neutral_dir() / f"{raw.stem}.jpg"
    assert out.is_file() and out.read_bytes() == b"heic bytes"
    assert session.counts["proof_neutral"] == 1
    assert "phone_sips=1" in (session.logs_dir() / "proof.log").read_text(encoding="utf-8")


def test_grade_keeps_phone_photos_colour_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session(
        name="phone",
        date="2026-12-22",
        path=str(tmp_path / "session"),
        color_stock="pro-neg-hi",
    )
    session.ensure_dirs()
    raw = session.raw_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001.HEIC"
    raw.write_bytes(b"heic bytes")
    called = []
    monkeypatch.setattr(
        grade.rt, "process", lambda **kwargs: called.append(kwargs) or []
    )
    cfg = _cfg(tmp_path, sips=_fake_sips(tmp_path), exiftool="")

    grade.run_grade(cfg, session, stock="acros")

    assert called == []  # RawTherapee never sees the phone file
    assert (session.graded_variant_dir("color") / f"{raw.stem}.jpg").is_file()
    assert not (session.graded_variant_dir("mono") / f"{raw.stem}.jpg").exists()
    assert session.counts["graded_phone"] == 1


def test_export_writes_print_and_web_for_phone_grade(tmp_path: Path) -> None:
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    session.ensure_dirs()
    graded = session.graded_variant_dir("mono") / "20261222_090000_iPhone-15-Pro_IMG_0001.jpg"
    graded.parent.mkdir(parents=True, exist_ok=True)
    graded.write_bytes(b"graded jpeg")
    cfg = _cfg(tmp_path, magick=_fake_magick(tmp_path), exiftool="")

    export.run_export(cfg, session, strip=False)

    assert (session.export_print_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001_print.jpg").is_file()
    assert (session.export_web_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001_web.jpg").is_file()
    assert session.counts["export_print"] == 1
    assert session.counts["export_web"] == 1
