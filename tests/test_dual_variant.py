"""GSD-308: dual-variant grade and export — mono (Acros) + color per frame.

End-to-end on synthetic sessions: a stand-in RawTherapee step, a stand-in
resize step, and a recorded exiftool stand-in. No real binaries needed.
"""

from __future__ import annotations

import os
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from domestic_soul_sniper import cli, export, import_card, meta, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.engines import rawtherapee as rt
from domestic_soul_sniper.export import run_export
from domestic_soul_sniper.grade import (
    COLOR_STOCKS,
    KNOWN_STOCKS,
    run_grade,
    run_preview,
)
from domestic_soul_sniper.meta import run_meta
from domestic_soul_sniper.paths import recipe_pp3
from domestic_soul_sniper.purge import delete_rejected, rejected_manifest
from domestic_soul_sniper.session import Session, load_session, save_session
from domestic_soul_sniper.status import build_status, format_human
from domestic_soul_sniper.tune import save_tune

STEMS = (
    "20261218_120001_X-E3_DSCF1001",
    "20261218_120002_X-E3_DSCF1002",
)


def _cfg(tmp_path: Path, color_stock: str = "pro-neg-hi") -> UserConfig:
    return UserConfig(
        creator="Ada Lovelace",
        copyright="(c) Ada Lovelace",
        contact="ada@example.com",
        archive_root=str(tmp_path),
        default_stock="acros",
        color_stock=color_stock,
        tools={
            "rawtherapee-cli": "/fake/rawtherapee-cli",
            "exiftool": "/fake/exiftool",
            "magick": "/fake/magick",
        },
    )


def _session(tmp_path: Path, *, color_stock: str | None = "pro-neg-hi") -> Session:
    root = tmp_path / "2026" / "2026-12-18-dual"
    session = Session(
        name="dual", date="2026-12-18", path=str(root), color_stock=color_stock
    )
    session.ensure_dirs()
    for stem in STEMS:
        (session.raw_dir() / f"{stem}.RAF").write_bytes(b"raw")
        (session.proof_neutral_dir() / f"{stem}.jpg").write_bytes(b"proof")
    return session


@pytest.fixture()
def fake_rt(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Stand-in RawTherapee: one call per variant, content names its stack."""
    calls: list[dict] = []

    def process(**kwargs) -> list[Path]:
        inputs = list(kwargs["inputs"])
        pp3 = [p.name for p in kwargs["pp3_files"]]
        out: Path = kwargs["output_dir"]
        out.mkdir(parents=True, exist_ok=True)
        calls.append({"inputs": inputs, "pp3": pp3, "out": out, **kwargs})
        label = f"{out.name}:{pp3[1]}:{pp3[-1]}".encode()
        produced = []
        for raw in inputs:
            target = out / f"{raw.stem}.jpg"
            target.write_bytes(label)
            produced.append(target)
        return produced

    monkeypatch.setattr(rt, "process", process)
    return calls


@pytest.fixture()
def fake_io(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stand-in magick resize + recorded exiftool commands."""
    resized: list[tuple[Path, Path]] = []

    def resize(magick, src, dest, long_edge, quality) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"web:" + Path(src).read_bytes())
        resized.append((Path(src), Path(dest)))

    monkeypatch.setattr(export, "_resize_long_edge", resize)
    monkeypatch.setattr(export, "_magick", lambda cfg: "/fake/magick")

    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(meta.subprocess, "run", fake_run)
    return {"resized": resized, "commands": commands}


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def test_dual_variant_grade_export_meta_and_purge(
    tmp_path: Path, fake_rt: list[dict], fake_io: dict
) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    save_tune(session.root(), {"exposure": 0.3})  # tune.pp3 exists

    # --- grade: one mono stack (with tune) + one color stack (no tune) ---
    run_grade(cfg, session)
    assert len(fake_rt) == 2
    mono_call, color_call = fake_rt
    assert mono_call["out"] == session.root() / "graded" / "mono"
    assert mono_call["pp3"] == ["base-neutral-xe3.pp3", "acros.pp3", "tune.pp3"]
    assert color_call["out"] == session.root() / "graded" / "color"
    assert color_call["pp3"] == ["base-neutral-xe3.pp3", "pro-neg-hi.pp3"]
    assert session.color_stock == "pro-neg-hi"

    for stem in STEMS:
        mono = session.graded_variant_dir("mono") / f"{stem}.jpg"
        color = session.graded_variant_dir("color") / f"{stem}.jpg"
        assert mono.is_file() and color.is_file()
        assert mono.read_bytes() != color.read_bytes()
    assert not list(session.graded_dir().glob("*.jpg"))  # nothing flat in dual mode

    # --- meta: the same policy reaches both variants ---
    run_meta(cfg, session, keywords=["street"])
    tag_cmd = fake_io["commands"][-1]
    tagged = {c for c in tag_cmd if c.endswith(".jpg")}
    assert len(tagged) == 4
    assert any("/graded/mono/" in t for t in tagged)
    assert any("/graded/color/" in t for t in tagged)
    assert session.counts["meta_tagged"] == 4

    # --- export: print + web packs for both variants ---
    fake_io["commands"].clear()
    run_export(cfg, session)
    for variant in ("mono", "color"):
        pdir = session.export_print_variant_dir(variant)
        wdir = session.export_web_variant_dir(variant)
        assert pdir == session.root() / "export" / "print" / variant
        assert wdir == session.root() / "export" / "web" / variant
        assert _files(pdir) == [f"{stem}_print.jpg" for stem in STEMS]
        assert _files(wdir) == [f"{stem}_web.jpg" for stem in STEMS]
        assert (pdir / f"{STEMS[0]}_print.jpg").read_bytes().startswith(variant.encode())

    # strip_sensitive and identity restamp both covered all four output sets
    outs = set()
    for variant in ("mono", "color"):
        for stem in STEMS:
            outs.add(session.export_print_variant_dir(variant) / f"{stem}_print.jpg")
            outs.add(session.export_web_variant_dir(variant) / f"{stem}_web.jpg")
    strip_cmd = next(c for c in fake_io["commands"] if "-GPS:all=" in c)
    assert {c for c in strip_cmd if c.endswith(".jpg")} == {str(p) for p in outs}
    restamp_cmd = next(
        c for c in fake_io["commands"] if any(x.startswith("-Artist=") for x in c)
    )
    assert {c for c in restamp_cmd if c.endswith(".jpg")} == {str(p) for p in outs}

    # --- status: per-variant counts + legacy keys keep their meaning ---
    status = build_status(session)
    counts = status["counts"]
    assert status["color_stock"] == "pro-neg-hi"
    assert status["variants"] == ["mono", "color"]
    assert counts["graded"] == 2
    assert counts["graded_mono"] == 2
    assert counts["graded_color"] == 2
    assert counts["export_print"] == 2
    assert counts["export_print_mono"] == 2
    assert counts["export_print_color"] == 2
    assert counts["export_web"] == 2
    assert counts["export_web_mono"] == 2
    assert counts["export_web_color"] == 2
    assert "variants: graded mono=2 color=2" in format_human(status)

    # --- reject: removes BOTH variants everywhere, manifest counts stay sane ---
    reject_marker = session.rejects_dir() / "DSCF1002"
    reject_marker.touch()
    old = time.time() - 40 * 86400
    os.utime(reject_marker, (old, old))  # past the cooling-off period
    manifest = rejected_manifest(session)
    assert manifest["images"] == 1
    assert manifest["raw"] == 1
    assert manifest["proofs"] == 1
    assert manifest["graded"] == 2
    assert manifest["graded_mono"] == 1
    assert manifest["graded_color"] == 1
    assert manifest["print"] == 2
    assert manifest["print_mono"] == 1
    assert manifest["print_color"] == 1
    assert manifest["web"] == 2
    assert manifest["web_mono"] == 1
    assert manifest["web_color"] == 1
    assert manifest["derivatives"] == 7
    assert manifest["files"] == 8

    result = delete_rejected(session, cfg=cfg, expected_files=manifest["files"])
    assert result["files"] == 8
    assert result["raw"] == 1
    assert result["derivatives"] == 7
    assert result["errors"] == []

    leftovers = [
        p
        for p in session.root().rglob("*DSCF1002*")
        if p.is_file() and p.parent != session.rejects_dir()
    ]
    assert leftovers == []
    for variant in ("mono", "color"):
        assert _files(session.graded_variant_dir(variant)) == [f"{STEMS[0]}.jpg"]
        assert _files(session.export_print_variant_dir(variant)) == [
            f"{STEMS[0]}_print.jpg"
        ]
        assert _files(session.export_web_variant_dir(variant)) == [
            f"{STEMS[0]}_web.jpg"
        ]
    assert session.counts["graded"] == 1
    assert session.counts["graded_mono"] == 1
    assert session.counts["graded_color"] == 1
    assert session.counts["export_print"] == 1
    assert session.counts["export_print_color"] == 1
    after = build_status(session)["counts"]
    assert after["export_web"] == 1
    assert after["export_web_mono"] == 1
    assert after["export_web_color"] == 1


def test_legacy_session_keeps_flat_layout_and_single_grade(
    tmp_path: Path, fake_rt: list[dict], fake_io: dict
) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path, color_stock=None)
    save_tune(session.root(), {"exposure": 0.3})
    # Prove the on-disk form of a legacy session: session.yaml with no color_stock.
    save_session(session)
    save_session(session)  # stable rewrite
    reloaded = load_session(session.root())
    assert reloaded.color_stock is None
    assert not reloaded.dual_variant()

    run_grade(cfg, reloaded)
    assert len(fake_rt) == 1
    call = fake_rt[0]
    assert call["out"] == reloaded.graded_dir()
    assert call["pp3"] == ["base-neutral-xe3.pp3", "acros.pp3", "tune.pp3"]
    assert _files(reloaded.graded_dir()) == [f"{stem}.jpg" for stem in STEMS]
    assert not (reloaded.graded_dir() / "mono").exists()
    assert not (reloaded.graded_dir() / "color").exists()

    run_export(cfg, reloaded)
    assert reloaded.export_print_dir() == reloaded.root() / "export" / "print"
    assert _files(reloaded.export_print_dir()) == [f"{stem}_print.jpg" for stem in STEMS]
    assert _files(reloaded.export_web_dir()) == [f"{stem}_web.jpg" for stem in STEMS]
    assert not (reloaded.export_print_dir() / "mono").exists()

    counts = build_status(reloaded)["counts"]
    assert counts["graded"] == 2
    assert counts["graded_mono"] == 2
    assert counts["graded_color"] == 0
    assert counts["export_print"] == 2
    assert counts["export_print_color"] == 0
    assert counts["export_web"] == 2
    assert counts["export_web_color"] == 0
    assert "variants:" not in format_human(build_status(reloaded))

    (reloaded.rejects_dir() / "DSCF1002").touch()
    manifest = rejected_manifest(reloaded)
    assert manifest == {
        "images": 1,
        "files": 5,
        "bytes": sum(
            p.stat().st_size
            for p in reloaded.root().rglob("*")
            if p.is_file() and "DSCF1002" in p.name
        ),
        "raw": 1,
        "proofs": 1,
        "graded": 1,
        "print": 1,
        "web": 1,
        "derivatives": 4,
    }


def test_color_stock_choices_velvia_recipe_and_validation(
    tmp_path: Path, fake_rt: list[dict]
) -> None:
    for stock in COLOR_STOCKS:
        assert recipe_pp3(stock).is_file()
    assert "velvia" in COLOR_STOCKS
    # color recipes never enable the black-and-white mixer; mono recipes do
    for stock in COLOR_STOCKS:
        assert "Enabled=false" in recipe_pp3(stock).read_text().split("[Black & White]")[1]
    assert "Enabled=true" in recipe_pp3("acros").read_text().split("[Black & White]")[1]
    for mono in KNOWN_STOCKS:
        assert recipe_pp3(mono).is_file()

    cfg = _cfg(tmp_path)
    session = _session(tmp_path, color_stock=None)
    run_grade(cfg, session, color_stock="velvia")
    assert session.color_stock == "velvia"
    assert len(fake_rt) == 2
    assert fake_rt[1]["pp3"] == ["base-neutral-xe3.pp3", "velvia.pp3"]

    with pytest.raises(ValueError, match="Unknown color stock"):
        run_grade(cfg, session, color_stock="kodachrome")
    assert session.color_stock == "velvia"


def test_color_stock_none_turns_off_color_variant(
    tmp_path: Path, fake_rt: list[dict]
) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    run_grade(cfg, session)
    assert session.dual_variant()

    run_grade(cfg, session, color_stock="none")
    assert session.color_stock is None
    assert fake_rt[-1]["out"] == session.graded_dir()


def test_preview_uses_variant_stacks(tmp_path: Path, fake_rt: list[dict]) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)

    names = run_preview(cfg, session, ["DSCF1001"], variant="mono")
    assert names == [f"{STEMS[0]}.jpg"]
    assert fake_rt[-1]["out"] == session.root() / "graded" / "mono"
    assert fake_rt[-1]["pp3"] == ["base-neutral-xe3.pp3", "acros.pp3"]

    names = run_preview(cfg, session, ["DSCF1001"], variant="color")
    assert names == [f"{STEMS[0]}.jpg"]
    assert fake_rt[-1]["out"] == session.root() / "graded" / "color"
    assert fake_rt[-1]["pp3"] == ["base-neutral-xe3.pp3", "pro-neg-hi.pp3"]

    legacy = _session(tmp_path / "legacy", color_stock=None)
    with pytest.raises(ValueError, match="no color_stock"):
        run_preview(cfg, legacy, ["DSCF1001"], variant="color")
    # legacy mono preview is unchanged: flat graded folder
    run_preview(cfg, legacy, ["DSCF1001"], variant="mono")
    assert fake_rt[-1]["out"] == legacy.graded_dir()


def test_import_sets_color_stock_from_config(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "card"
    source.mkdir()
    (source / "DSCF1001.RAF").write_bytes(b"raf bytes")
    monkeypatch.setattr(
        import_card,
        "_exiftool_batch",
        lambda paths, exiftool: {
            str(p): {"DateTimeOriginal": "2026:12:18 08:00:00", "Model": "X-E3"}
            for p in paths
        },
    )
    cfg = UserConfig(
        archive_root=str(tmp_path / "archive"),
        color_stock="velvia",
        tools={"exiftool": "fake-exiftool"},
        raw_backup_enabled=False,
    )

    fresh = import_card.import_photos(
        cfg, source, name="from-card", shoot_date=date(2026, 12, 18), prompt=False
    )
    assert fresh.color_stock == "velvia"
    again = import_card.import_photos(
        cfg, source, name="from-card", shoot_date=date(2026, 12, 18), prompt=False
    )
    assert again.color_stock == "velvia"

    legacy = import_card.import_photos(
        cfg,
        source,
        name="single-stock",
        shoot_date=date(2026, 12, 18),
        prompt=False,
        color_stock="none",
    )
    assert legacy.color_stock is None
    assert not legacy.dual_variant()


def test_web_view_and_items_follow_variant(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    session = _session(tmp_path)
    mono_dir = session.root() / "graded" / "mono"
    color_dir = session.root() / "graded" / "color"
    mono_dir.mkdir(parents=True)
    color_dir.mkdir(parents=True)
    for stem in STEMS:
        (mono_dir / f"{stem}.jpg").write_bytes(b"mono")
        (color_dir / f"{stem}.jpg").write_bytes(b"color")
    web._exif_cache.clear()

    assert web._view_dir(session, "graded") == mono_dir
    assert web._view_dir(session, "graded", "color") == color_dir
    assert web._view_dir(session, "print", "color") == session.root() / "export" / "print" / "color"
    items = web._items(cfg, session, "graded", variant="color")
    assert [i["file"] for i in items] == [f"{stem}.jpg" for stem in STEMS]
    mono_items = web._items(cfg, session, "graded")
    assert [i["stem"] for i in mono_items] == list(STEMS)

    legacy = _session(tmp_path / "legacy", color_stock=None)
    (legacy.graded_dir() / f"{STEMS[0]}.jpg").write_bytes(b"mono")
    assert web._view_dir(legacy, "graded", "color") == legacy.graded_dir()
    web._exif_cache.clear()


def test_cli_parses_color_stock_flags() -> None:
    parser = cli.build_parser()
    grade_args = parser.parse_args(["grade", "sess", "--color-stock", "velvia"])
    assert grade_args.color_stock == "velvia"
    assert grade_args.stock is None
    import_args = parser.parse_args(["import", "src", "--color-stock", "none"])
    assert import_args.color_stock == "none"
    plain = parser.parse_args(["grade", "sess"])
    assert plain.color_stock is None
