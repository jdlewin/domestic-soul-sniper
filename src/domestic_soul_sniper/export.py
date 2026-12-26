"""Export print and web JPEGs from graded output."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

import yaml

from .config import UserConfig
from .meta import strip_sensitive
from .paths import export_recipe
from .session import Session, frame_stem, list_jpegs, save_session


def _magick(cfg: UserConfig) -> str | None:
    return cfg.tools.get("magick") or shutil.which("magick") or cfg.tools.get("convert") or shutil.which(
        "convert"
    )


def _ffmpeg(cfg: UserConfig) -> str | None:
    """ffmpeg — the web-resize fallback when ImageMagick is absent (GSD-87)."""
    return cfg.tools.get("ffmpeg") or shutil.which("ffmpeg")


def _load_export_spec(name: str = "default") -> dict:
    data = yaml.safe_load(export_recipe(name).read_text(encoding="utf-8")) or {}
    return data


def _resize_long_edge_ffmpeg(
    ffmpeg: str, src: Path, dest: Path, long_edge: int, quality: int
) -> None:
    """Resize one JPEG to fit ``long_edge`` with ffmpeg; never upscales."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # ffmpeg qscale runs 2 (best) .. 31 (worst); map 0-100 quality onto it.
    qscale = str(max(2, min(31, round(31 - quality * 31 / 100))))
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-vf", f"scale='min({int(long_edge)},iw)':-2",
        "-q:v", qscale, str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(
            f"ffmpeg resize failed for {src.name}: {(proc.stderr or proc.stdout).strip()[:300]}"
        )


def _resize_long_edge(magick: str, src: Path, dest: Path, long_edge: int, quality: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    # ImageMagick geometry: long edge via '>' only shrink
    geom = f"{long_edge}x{long_edge}>"
    cmd = [
        magick,
        str(src),
        "-colorspace",
        "sRGB",
        "-filter",
        "Lanczos",
        "-resize",
        geom,
        "-quality",
        str(quality),
        "-sharpen",
        "0x0.5",
        str(dest),
    ]
    # older convert uses same argv0
    if Path(magick).name == "convert":
        cmd = [magick, str(src), "-colorspace", "sRGB", "-resize", geom, "-quality", str(quality), str(dest)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dest.is_file():
        raise RuntimeError(f"resize failed: {proc.stderr or proc.stdout}")


def _graded_sources(session: Session) -> list[tuple[str, Path]]:
    """(variant, graded JPEG) pairs from every variant folder, mono first."""
    pairs: list[tuple[str, Path]] = []
    for variant, directory in session.variant_dirs("graded").items():
        pairs.extend((variant, path) for path in list_jpegs(directory))
    return pairs


def run_export(
    cfg: UserConfig,
    session: Session,
    pack: str = "default",
    strip: bool | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Session:
    graded = _graded_sources(session)
    if not graded:
        raise FileNotFoundError("No graded JPEGs — run photo grade first")

    # If selects exist, only export graded files that match targets
    targets = {p.stem for p in session.target_raws()}
    if session.select_stems() is not None:
        graded = [(v, g) for v, g in graded if frame_stem(g) in targets]

    spec = _load_export_spec(pack)
    web_spec = spec.get("web") or {}
    web_q = int(web_spec.get("quality") or 88)
    web_edge = int(web_spec.get("long_edge") or 2048)
    if strip is None:
        strip = bool(spec.get("strip_sensitive", True))

    magick = _magick(cfg)
    ffmpeg_exe = None if magick else _ffmpeg(cfg)
    web_fullres_fallback = False
    variants = list(dict.fromkeys(variant for variant, _ in graded))
    print_dirs = {v: session.export_print_variant_dir(v) for v in variants}
    web_dirs = {v: session.export_web_variant_dir(v) for v in variants}
    for directory in list(print_dirs.values()) + list(web_dirs.values()):
        directory.mkdir(parents=True, exist_ok=True)

    print_outs: list[Path] = []
    web_outs: list[Path] = []

    total = len(graded) + 1
    if progress_cb:
        progress_cb(0, total, "exporting print and web images")
    for index, (variant, src) in enumerate(graded, start=1):
        stem = frame_stem(src)
        print_dest = print_dirs[variant] / f"{stem}_print.jpg"
        web_dest = web_dirs[variant] / f"{stem}_web.jpg"

        # print: graded JPEG is already full-res sRGB q95 from RT — copy,
        # don't decompress/re-encode (pure generation loss). Was: magick
        # re-encode at q95 on every export.
        shutil.copy2(src, print_dest)
        print_outs.append(print_dest)

        if magick:
            _resize_long_edge(magick, src, web_dest, web_edge, web_q)
        elif ffmpeg_exe:
            _resize_long_edge_ffmpeg(ffmpeg_exe, src, web_dest, web_edge, web_q)
        else:
            # no magick and no ffmpeg: full-res copy is NOT a 2048 web file — flag loudly.
            shutil.copy2(src, web_dest)
            web_fullres_fallback = True
        web_outs.append(web_dest)
        if progress_cb:
            progress_cb(index, total, "exporting print and web images")

    all_outs = print_outs + web_outs
    if strip:
        strip_sensitive(
            cfg,
            all_outs,
            log_path=session.logs_dir() / "export-strip.log",
        )

    # Re-apply non-sensitive identity after strip if needed
    _restamp_identity(cfg, session, all_outs)
    if progress_cb:
        progress_cb(total, total, "finishing export metadata")

    live = session.output_counts()
    session.counts["export_print"] = live["export_print"]
    session.counts["export_web"] = live["export_web"]
    if session.dual_variant():
        session.counts["export_print_mono"] = live["export_print_mono"]
        session.counts["export_print_color"] = live["export_print_color"]
        session.counts["export_web_mono"] = live["export_web_mono"]
        session.counts["export_web_color"] = live["export_web_color"]
    session.counts["export_web_fullres_fallback"] = int(web_fullres_fallback)
    session.stages.exported = True
    save_session(session)
    if web_fullres_fallback:
        print("WARNING: magick not found — web exports are full-res copies, NOT 2048px")
    return session


def _restamp_identity(cfg: UserConfig, session: Session, files: list[Path]) -> None:
    if not files:
        return
    et = cfg.tools.get("exiftool") or shutil.which("exiftool")
    if not et:
        return
    cmd = [et, "-overwrite_original", "-P", "-sep", ", "]
    if cfg.creator:
        cmd.append(f"-Artist={cfg.creator}")
        cmd.append(f"-Creator={cfg.creator}")
    if cfg.copyright:
        cmd.append(f"-Copyright={cfg.copyright}")
        cmd.append(f"-Rights={cfg.copyright}")
    if session.keywords and not session.frame_keywords:
        joined = ", ".join(session.keywords)
        cmd.extend(["-sep", ", ", f"-Keywords={joined}", f"-Subject={joined}"])
    cmd.extend(str(p) for p in files)
    subprocess.run(cmd, capture_output=True, text=True, check=False)

    if session.frame_keywords:
        groups: dict[tuple[str, ...], list[Path]] = {}
        for p in files:
            stem = frame_stem(p)
            tags = session.frame_keywords.get(stem)
            if tags is not None:
                groups.setdefault(tuple(tags), []).append(p)
        for tags, group in groups.items():
            kcmd = [et, "-overwrite_original", "-P"]
            if tags:
                joined = ", ".join(tags)
                kcmd.extend(["-sep", ", ", f"-Keywords={joined}", f"-Subject={joined}"])
            else:
                kcmd.extend(["-Keywords=", "-Subject="])
            kcmd.extend(str(p) for p in group)
            subprocess.run(kcmd, capture_output=True, text=True, check=False)
