"""HEIC phone photos: import, ffmpeg proof, colour-only grade, export (GSD-87)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from domestic_soul_sniper import export, grade, import_card, proof
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import Session


def _fake_ffmpeg(tmp_path: Path) -> str:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(
        f"""#!{sys.executable}
import sys
args = sys.argv[1:]
src = args[args.index("-i") + 1]
data = open(src, "rb").read()
open(args[-1], "wb").write(b"\\xff\\xd8" + data)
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


def test_proof_uses_ffmpeg_for_heic(tmp_path: Path) -> None:
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    session.ensure_dirs()
    raw = session.raw_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001.HEIC"
    raw.write_bytes(b"heic bytes")
    cfg = _cfg(tmp_path, ffmpeg=_fake_ffmpeg(tmp_path), exiftool="")

    proof.run_proof(cfg, session, use_rt_fallback=False)

    out = session.proof_neutral_dir() / f"{raw.stem}.jpg"
    assert out.is_file() and out.read_bytes().endswith(b"heic bytes")
    assert session.counts["proof_neutral"] == 1
    assert "phone_ffmpeg=1" in (session.logs_dir() / "proof.log").read_text(encoding="utf-8")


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
    cfg = _cfg(tmp_path, ffmpeg=_fake_ffmpeg(tmp_path), exiftool="")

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


def test_export_web_falls_back_to_ffmpeg_when_no_magick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ImageMagick here: web export must use ffmpeg, not copy at full size."""
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    session.ensure_dirs()
    graded = session.graded_variant_dir("mono") / "20261222_090000_iPhone-15-Pro_IMG_0001.jpg"
    graded.parent.mkdir(parents=True, exist_ok=True)
    graded.write_bytes(b"graded jpeg")
    monkeypatch.setattr(export, "_magick", lambda cfg: None)
    cfg = _cfg(tmp_path, ffmpeg=_fake_ffmpeg(tmp_path), exiftool="")

    export.run_export(cfg, session, strip=False)

    assert (session.export_web_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001_web.jpg").is_file()
    assert session.counts["export_web_fullres_fallback"] == 0


def test_list_raws_missing_raw_folder_returns_empty(tmp_path: Path) -> None:
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    assert not session.raw_dir().exists()

    assert session.list_raws() == []


def test_run_preview_phone_only_skips_camera_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session(name="phone", date="2026-12-22", path=str(tmp_path / "session"))
    session.ensure_dirs()
    raw = session.raw_dir() / "20261222_090000_iPhone-15-Pro_IMG_0001.HEIC"
    raw.write_bytes(b"heic bytes")

    def _no_stack(*args: object, **kwargs: object) -> list[Path]:
        raise AssertionError("phone-only preview built the camera look stack")

    monkeypatch.setattr(grade, "grade_stack", _no_stack)
    cfg = _cfg(tmp_path, ffmpeg=_fake_ffmpeg(tmp_path), exiftool="")

    produced = grade.run_preview(cfg, session, [raw.stem], stock="acros")

    out = session.graded_variant_dir("mono") / f"{raw.stem}.jpg"
    assert out.is_file()
    assert produced == [out.name]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_real_ffmpeg_end_to_end_heic_phone_session(tmp_path: Path) -> None:
    """Real HEIC through import -> proof -> grade -> export with ffmpeg.

    The seed is a tiny HEVC frame in an MP4 container named .HEIC (this
    ffmpeg build has no HEIF muxer, but its decoder reads it back fine).
    Skipped where ffmpeg cannot encode the seed.  Tool-path check: every
    stage must emit a real JPEG.
    """
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    heic = tmp_path / "phone" / "IMG_0001.HEIC"
    heic.parent.mkdir(parents=True)
    enc = subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=red:s=64x64",
            "-frames:v", "1", "-c:v", "libx265", "-tag:v", "hvc1",
            "-f", "mp4", str(heic),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if enc.returncode != 0 or not heic.is_file():
        pytest.skip(f"ffmpeg cannot encode a HEIC seed here: {enc.stderr[:200]}")

    session = import_card.import_photos(
        _cfg(tmp_path, ffmpeg=ffmpeg, exiftool="/usr/bin/true"),
        tmp_path / "phone",
        name="phone-e2e",
        shoot_date=date(2026, 12, 22),
        prompt=False,
    )
    raw = session.list_raws()[0]
    assert raw.suffix == ".HEIC"

    proof.run_proof(_cfg(tmp_path, ffmpeg=ffmpeg, exiftool="/usr/bin/true"), session, use_rt_fallback=False)
    proof_out = session.proof_neutral_dir() / f"{raw.stem}.jpg"
    assert proof_out.read_bytes()[:2] == b"\xff\xd8"

    grade.run_grade(_cfg(tmp_path, ffmpeg=ffmpeg, exiftool="/usr/bin/true"), session)
    graded = session.graded_variant_dir("color") / f"{raw.stem}.jpg"
    assert graded.read_bytes()[:2] == b"\xff\xd8"

    export.run_export(
        _cfg(tmp_path, ffmpeg=ffmpeg, exiftool="/usr/bin/true"),
        session,
        strip=False,
    )
    assert (session.export_print_variant_dir("color") / f"{raw.stem}_print.jpg").is_file()
    assert (session.export_web_variant_dir("color") / f"{raw.stem}_web.jpg").is_file()
    assert session.counts["export_web_fullres_fallback"] == 0
