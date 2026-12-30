"""Mono (ACROS and friends) and color stock grading, one variant per look."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .config import UserConfig
from .engines import rawtherapee as rt
from .paths import recipe_pp3
from .session import (
    VARIANT_COLOR,
    VARIANT_MONO,
    VARIANTS,
    Session,
    save_session,
)
from .tune import PARAMS as TUNE_PARAMS
from .tune import load_tune, overlay_pp3, render_pp3, save_tune

KNOWN_STOCKS = (
    "acros",
    "acros-ye",
    "acros-r",
    "acros-g",
    "astia",
    "velvia",
    "pro-neg-hi",
)

#: Color variant stocks (the second picture every kept frame gets, GSD-308).
COLOR_STOCKS = ("pro-neg-hi", "astia", "velvia")


def validate_color_stock(value: str | None) -> str | None:
    """Normalize a color stock. None / "" / "none" means no color variant."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text == "none":
        return None
    if text not in COLOR_STOCKS:
        raise ValueError(
            f"Unknown color stock {text!r}; known: {', '.join(COLOR_STOCKS)}, none"
        )
    return text


def _targets_for_stems(session: Session, stems: list[str]) -> list[Path]:
    """Resolve UI stems to raw files without applying session cull flags."""
    wanted = {Path(s).stem for s in stems if s}
    if not wanted:
        raise ValueError("no stems requested")
    targets = []
    matched = set()
    for raw in session.list_raws():
        stem = raw.stem
        orig = stem.split("_")[-1] if "_" in stem else stem
        for request in wanted:
            if stem == request or orig == request or stem.endswith(request):
                targets.append(raw)
                matched.add(request)
                break
    missing = wanted - matched
    if missing:
        raise FileNotFoundError(f"no RAF matched {sorted(missing)}")
    return targets


def grade_stack(
    session: Session, stock: str, *, variant: str, tune_params: dict | None = None
) -> list[Path]:
    """PP3 stack for one grade variant.

    Mono: base + mono stock + the tune overlay (the session's saved tune, or
    an in-memory override when ``tune_params`` is given — used by the look
    grid so browsing never touches ``tune.yaml``/``tune.pp3``). Color: base
    + color stock only. The tune overlay is deliberately mono-only (GSD-308
    decision) so Acros tuning cannot skew the color look.
    """
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; want {', '.join(VARIANTS)}")
    base = recipe_pp3("base-neutral-xe3")
    if variant == VARIANT_COLOR:
        color = validate_color_stock(session.color_stock)
        if color is None:
            raise ValueError("session has no color_stock; cannot build a color stack")
        return [base, recipe_pp3(color)]
    stack = [base, recipe_pp3(stock)]
    tune = tune_overlay_path(tune_params) if tune_params is not None else overlay_pp3(session.root())
    if tune is not None:
        stack.append(tune)
    return stack


def run_grade(
    cfg: UserConfig,
    session: Session,
    stock: str | None = None,
    stems: list[str] | None = None,
    color_stock: str | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Session:
    stock = (stock or cfg.default_stock or "acros").lower()
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}")

    # An explicit --color-stock switches this session to dual-variant output
    # ("none" switches it back to the legacy single-stock layout).
    if color_stock is not None:
        session.color_stock = validate_color_stock(color_stock)
    else:
        session.color_stock = validate_color_stock(session.color_stock)

    if stems is None:
        # The grade pass is the contact sheet for visual comparison: include
        # picks and undecided frames, excluding only explicit rejects.
        targets = session.grading_raws()
    else:
        targets = _targets_for_stems(session, stems)
    if not targets:
        raise FileNotFoundError(
            f"No target photos (raw empty or selects matched nothing) in {session.root()}"
        )

    from .import_card import is_phone_photo

    phone_targets = [p for p in targets if is_phone_photo(p)]
    camera_targets = [p for p in targets if not is_phone_photo(p)]

    dual = session.dual_variant()
    variants = list(VARIANTS) if dual else [VARIANT_MONO]
    cli = cfg.tools.get("rawtherapee-cli")
    produced_by_variant: dict[str, list[Path]] = {v: [] for v in variants}
    if camera_targets:
        for variant in variants:
            out_dir = session.graded_variant_dir(variant)
            out_dir.mkdir(parents=True, exist_ok=True)
            pp3_stack = grade_stack(session, stock, variant=variant)
            log_name = f"grade-{variant}.log" if dual else f"grade-{stock}.log"
            label = f"grading {variant} frames" if dual else "grading frames"
            produced = rt.process(
                inputs=camera_targets,
                output_dir=out_dir,
                pp3_files=pp3_stack,
                cli=cli,
                jpeg_quality=95,
                fast=False,
                log_path=session.logs_dir() / log_name,
                progress=(
                    (lambda done, total, label=label: progress_cb(done, total, label))
                    if progress_cb
                    else None
                ),
            )
            produced_by_variant[variant] = produced

    # Phone photos stay colour for now (GSD-87): skip RawTherapee and decode
    # each HEIC straight to a JPEG in the colour folder (flat folder on a
    # legacy single-stock session).
    phone_produced: list[Path] = []
    if phone_targets:
        from .proof import _ffmpeg, convert_phone_photo

        phone_dir = session.graded_variant_dir(
            VARIANT_COLOR if dual else VARIANT_MONO
        )
        phone_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = _ffmpeg(cfg)
        for src in phone_targets:
            phone_produced.append(
                convert_phone_photo(
                    src, phone_dir / f"{src.stem}.jpg", ffmpeg=ffmpeg_exe, long_edge=None
                )
            )

    session.stock = stock
    session.counts["last_graded"] = (
        len(produced_by_variant.get(VARIANT_MONO, [])) + len(phone_produced)
    )
    session.counts["graded_phone"] = len(
        {
            p.stem
            for v in variants
            for p in session.graded_variant_dir(v).glob("*.jpg")
            if p.stem
            in {raw.stem for raw in session.list_raws() if is_phone_photo(raw)}
        }
    )
    if stems is None:
        session.counts["grade_targets"] = len(targets)
    # A partial regrade must not make the session look only partially graded:
    # counts always come from what is on disk.
    live = session.output_counts()
    session.counts["graded"] = live["graded"]
    session.counts["graded_mono"] = live["graded_mono"]
    if dual:
        session.counts["graded_color"] = live["graded_color"]
    session.stages.graded = True
    save_session(session)
    return session


def run_preview(
    cfg: UserConfig,
    session: Session,
    stems: list[str],
    stock: str | None = None,
    variant: str = VARIANT_MONO,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[str]:
    """Grade specific stems (by full or short stem) with current tune stack.

    Returns output filenames in this variant's graded folder. Does not alter
    selects/stages counts except marking graded=True. Used by web UI tune
    previews (mono variant: the tune overlay is mono-only).
    """
    stock = (stock or session.stock or cfg.default_stock or "acros").lower()
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}")
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; want {', '.join(VARIANTS)}")
    if variant == VARIANT_COLOR and not session.dual_variant():
        raise ValueError("session has no color_stock; color preview needs a dual-variant session")
    targets = _targets_for_stems(session, stems)

    from .import_card import is_phone_photo

    camera_targets = [p for p in targets if not is_phone_photo(p)]
    phone_targets = [p for p in targets if is_phone_photo(p)]

    out_dir = session.graded_variant_dir(variant)
    out_dir.mkdir(parents=True, exist_ok=True)
    dual = session.dual_variant()
    log_name = f"grade-preview-{variant}.log" if dual else "grade-preview.log"
    produced: list[Path] = []
    if camera_targets:
        pp3_stack = grade_stack(session, stock, variant=variant)
        produced = rt.process(
            inputs=camera_targets,
            output_dir=out_dir,
            pp3_files=pp3_stack,
            cli=cfg.tools.get("rawtherapee-cli"),
            jpeg_quality=85,
            fast=True,
            log_path=session.logs_dir() / log_name,
            chunk_size=5,
            progress=(
                (lambda done, total: progress_cb(done, total, "rendering grading previews"))
                if progress_cb
                else None
            ),
        )
    if phone_targets:
        # Phone photos stay colour: any preview writes a colour JPEG.
        from .proof import _ffmpeg, convert_phone_photo

        phone_dir = session.graded_variant_dir(VARIANT_COLOR if dual else VARIANT_MONO)
        phone_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = _ffmpeg(cfg)
        phone_produced = [
            convert_phone_photo(src, phone_dir / f"{src.stem}.jpg", ffmpeg=ffmpeg_exe)
            for src in phone_targets
        ]
        if phone_dir == out_dir:
            produced = produced + phone_produced
    if variant == VARIANT_MONO:
        session.stock = stock
    session.stages.graded = True
    live = session.output_counts()
    session.counts["graded"] = live["graded"]
    session.counts["graded_mono"] = live["graded_mono"]
    if dual:
        session.counts["graded_color"] = live["graded_color"]
    save_session(session)
    return [p.name for p in produced]


# ---------------------------------------------------------------------------
# GSD-340 slice 1: look-comparison grid for the focused frame (mono variant).
# Renders one frame per look into a persistent cache — browsing the grid
# never writes graded files, session stock, or the saved tune.
# ---------------------------------------------------------------------------

GRID_TILE_EDGE = 640
#: Bump when the tile pipeline changes (resize, quality) so old caches miss.
GRID_RENDERER_VERSION = "grid-v1"
GRID_RAW_SUFFIXES = (".raf", ".cr2", ".nef")


def grid_cache_dir() -> Path:
    override = os.environ.get("DOMESTIC_SOUL_SNIPER_GRID_CACHE")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".cache"
    return root / "domestic-soul-sniper" / "grid"


def normalize_tune(params: dict) -> dict[str, float]:
    """Clamp a tune dict into range without raising (grid-friendly)."""
    clean = {k: float(v[0]) for k, v in TUNE_PARAMS.items()}
    for k, lo_hi in ((k, (v[1], v[2])) for k, v in TUNE_PARAMS.items()):
        try:
            clean[k] = max(lo_hi[0], min(lo_hi[1], float(params[k])))
        except (KeyError, TypeError, ValueError):
            continue
    return clean


def tune_overlay_path(params: dict) -> Path:
    """Render a tune override to a cache pp3 (stable path = cache hit)."""
    clean = normalize_tune(params)
    key = hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()[:16]
    grid = grid_cache_dir()
    grid.mkdir(parents=True, exist_ok=True)
    path = grid / f"tune-{key}.pp3"
    if not path.is_file():
        path.write_text(render_pp3(clean), encoding="utf-8")
    return path


def _grid_steps(key: str, value: float) -> list[tuple[float, str]]:
    """(+step, label), (−step, label) for one tune param, clamped."""
    _default, lo, hi, step = TUNE_PARAMS[key]
    out = []
    for sign in (1, -1):
        moved = value + sign * step
        moved = max(lo, min(hi, moved))
        if abs(moved - value) < 1e-9:
            continue  # already at the bound: no distinct tile
        out.append((moved, f"{key} {'+' if sign > 0 else '−'}{abs(step):g}"))
    return out


def grid_tile_specs(session: Session, mode: str) -> list[dict]:
    """Tile specs for the grid: stock tiles, or tune-step tiles."""
    if mode == "stocks":
        return [{"label": stock, "stock": stock, "tune": None} for stock in KNOWN_STOCKS]
    if mode == "steps":
        base = load_tune(session.root())
        stock = session.stock or "acros"
        specs = [{"label": "current", "stock": stock, "tune": None}]
        for key, value in base.items():
            for moved, label in _grid_steps(key, value):
                specs.append({
                    "label": label,
                    "stock": stock,
                    "tune": {**base, key: moved},
                })
        return specs
    raise ValueError(f"unknown grid mode {mode!r} (stocks or steps)")


def _grid_raw(session: Session, stem: str) -> Path:
    targets = _targets_for_stems(session, [stem])
    raw = targets[0]
    if raw.suffix.lower() not in GRID_RAW_SUFFIXES:
        raise ValueError(
            f"the look grid renders RAW frames; {raw.name} is {raw.suffix or 'not RAW'}"
        )
    return raw


def _shrink_to_tile(cfg: UserConfig, src: Path, dest: Path) -> None:
    magick = cfg.tools.get("magick") or shutil.which("magick") or cfg.tools.get("convert")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if magick:
        proc = subprocess.run(
            [magick, str(src), "-auto-orient", "-thumbnail",
             f"{GRID_TILE_EDGE}x{GRID_TILE_EDGE}>", "-quality", "72", "-strip",
             f"jpeg:{dest}"],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return
        raise RuntimeError(f"tile resize failed for {src.name}")
    shutil.copy2(src, dest)


def render_grid_tiles(
    cfg: UserConfig,
    session: Session,
    stem: str,
    mode: str,
    *,
    progress: Callable[[int, int, str], None] | None = None,
) -> list[dict]:
    """Render (or reuse from cache) one tile per look for a single frame."""
    raw = _grid_raw(session, stem)
    specs = grid_tile_specs(session, mode)
    grid = grid_cache_dir()
    grid.mkdir(parents=True, exist_ok=True)
    stat = raw.stat()
    tiles: list[dict] = []
    cli = cfg.tools.get("rawtherapee-cli")
    for index, spec in enumerate(specs, start=1):
        if progress:
            progress(index - 1, len(specs), spec["label"])
        tune_json = json.dumps(spec["tune"], sort_keys=True) if spec["tune"] else ""
        key = hashlib.sha256(
            "|".join([
                str(session.root()), raw.name, str(stat.st_size),
                str(int(stat.st_mtime)), spec["stock"], tune_json,
                GRID_RENDERER_VERSION,
            ]).encode()
        ).hexdigest()
        cache = grid / f"{key}.jpg"
        if not (cache.is_file() and cache.stat().st_size > 0):
            stack = grade_stack(
                session, spec["stock"], variant=VARIANT_MONO, tune_params=spec["tune"]
            )
            work = grid / f"tmp-{key}"
            try:
                produced = rt.process(
                    inputs=[raw],
                    output_dir=work,
                    pp3_files=stack,
                    cli=cli,
                    jpeg_quality=85,
                    fast=True,
                    chunk_size=1,
                )
                if not produced:
                    raise RuntimeError(f"RawTherapee produced no tile for {spec['label']}")
                _shrink_to_tile(cfg, produced[0], cache)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        tiles.append({
            "token": key,
            "label": spec["label"],
            "stock": spec["stock"],
            "tune": spec["tune"],
        })
        if progress:
            progress(index, len(specs), spec["label"])
    return tiles


def apply_look_tile(
    cfg: UserConfig,
    session: Session,
    stem: str,
    stock: str,
    tune_params: dict | None = None,
) -> list[str]:
    """Grade exactly one frame with a tile's look, full quality.

    Unlike run_grade this never changes session.stock or the saved tune;
    it only rewrites that frame's mono graded JPEG and refreshes counts.
    """
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}")
    raw = _grid_raw(session, stem)
    stack = grade_stack(
        session, stock, variant=VARIANT_MONO, tune_params=tune_params
    )
    out_dir = session.graded_variant_dir(VARIANT_MONO)
    out_dir.mkdir(parents=True, exist_ok=True)
    produced = rt.process(
        inputs=[raw],
        output_dir=out_dir,
        pp3_files=stack,
        cli=cfg.tools.get("rawtherapee-cli"),
        jpeg_quality=95,
        fast=False,
        log_path=session.logs_dir() / "grade-tile-mono.log",
        chunk_size=1,
    )
    if not produced:
        raise RuntimeError(f"RawTherapee produced no output for {raw.name}")
    live = session.output_counts()
    session.counts["graded"] = live["graded"]
    session.counts["graded_mono"] = live["graded_mono"]
    session.counts["graded_color"] = live["graded_color"]
    session.stages.graded = True
    save_session(session)
    return [p.name for p in produced]


def set_look_default(
    session: Session, stock: str | None, tune_params: dict | None
) -> dict:
    """Make a tile's look the session default: stock + saved tune."""
    changed: dict = {}
    if stock is not None:
        if stock not in KNOWN_STOCKS:
            raise ValueError(
                f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}"
            )
        session.stock = stock
        changed["stock"] = stock
    if tune_params is not None:
        changed["tune"] = save_tune(session.root(), tune_params)
    save_session(session)
    return changed
