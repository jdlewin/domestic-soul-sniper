"""Mono (ACROS and friends) and color stock grading, one variant per look."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
from .tune import defaults as tune_defaults
from .tune import load_tune, overlay_pp3, render_pp3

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
    session: Session,
    stock: str,
    *,
    variant: str,
    tune_params: dict[str, float] | None = None,
) -> list[Path]:
    """PP3 stack for one grade variant.

    Mono: base + mono stock + the session tune.pp3 overlay (tune.yaml was tuned
    against Acros proofs). Color: base + color stock only. The tune overlay is
    deliberately mono-only (GSD-308 decision) so Acros tuning cannot skew the
    color look.

    ``tune_params`` renders the mono tune overlay from these values instead of
    the session's saved tune.pp3 (GSD-340 look-comparison steps). For the
    color variant a color stock passed as ``stock`` wins over the session
    default so a tile can preview any color stock.
    """
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; want {', '.join(VARIANTS)}")
    base = recipe_pp3("base-neutral-xe3")
    if variant == VARIANT_COLOR:
        chosen = stock if stock in COLOR_STOCKS else session.color_stock
        color = validate_color_stock(chosen)
        if color is None:
            raise ValueError("session has no color_stock; cannot build a color stack")
        return [base, recipe_pp3(color)]
    stack = [base, recipe_pp3(stock)]
    if tune_params is not None:
        stack.append(_tune_params_pp3(tune_params))
    else:
        tune = overlay_pp3(session.root())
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
# Look-comparison grid (GSD-340 slice 1): render every look for one frame into
# a cache, never touching the graded dir, session stock, tune files or stages.
# ---------------------------------------------------------------------------

GRID_MODES = ("stocks", "steps")
#: Display long edge for one tile (my starting pick; JD to set).
GRID_TILE_EDGE = 480
#: Bump when the stack or tile encoding changes, to invalidate the cache.
RENDERER_VERSION = "grid-1"
_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def grid_cache_dir() -> Path:
    override = os.environ.get("DOMESTIC_SOUL_SNIPER_GRID_CACHE")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".cache"
    return root / "domestic-soul-sniper" / "grid"


def _clean_tune_params(params: dict[str, float]) -> dict[str, float]:
    """Clamp override tune values to the tune module's ranges."""
    clean = tune_defaults()
    for key, value in params.items():
        if key not in clean:
            raise ValueError(f"unknown tune parameter {key!r}")
        lo, hi = TUNE_PARAMS[key][1], TUNE_PARAMS[key][2]
        clean[key] = round(max(lo, min(hi, float(value))), 4)
    return clean


def _tune_params_pp3(params: dict[str, float]) -> Path:
    """Render override tune values to a cached PP3 (one file per value set)."""
    clean = _clean_tune_params(params)
    text = _tune_key(clean)
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    path = grid_cache_dir() / "pp3" / f"tune-{key}.pp3"
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_pp3(clean), encoding="utf-8")
    return path


def grid_tile_specs(session: Session, mode: str) -> list[dict[str, Any]]:
    """Tile specs for one grid mode: label, stock, variant, tune override.

    stocks: every stock selectable in the grading pane; color stocks only on a
    dual-variant session (a color look needs color_stock). steps: current tune
    +/- one step per tune parameter, clamped, mono only, same-look tiles at a
    bound dropped.
    """
    if mode not in GRID_MODES:
        raise ValueError(f"unknown grid mode {mode!r}; want {', '.join(GRID_MODES)}")
    if mode == "stocks":
        specs: list[dict[str, Any]] = []
        for stock in KNOWN_STOCKS:
            if stock in COLOR_STOCKS:
                if session.dual_variant():
                    specs.append(
                        {"label": stock, "stock": stock,
                         "variant": VARIANT_COLOR, "tune": None}
                    )
            else:
                specs.append(
                    {"label": stock, "stock": stock,
                     "variant": VARIANT_MONO, "tune": None}
                )
        return specs
    current = load_tune(session.root())
    stock = (session.stock or "acros").lower()
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"unknown session stock {stock!r}")
    specs = []
    for name, (_default, lo, hi, step) in TUNE_PARAMS.items():
        base = current[name]
        for direction in (-1, 1):
            value = round(max(lo, min(hi, base + direction * step)), 4)
            if value == base:  # clamped at the bound: same look, no tile
                continue
            params = dict(current)
            params[name] = value
            sign = "+" if direction > 0 else "-"
            specs.append(
                {"label": f"{name} {sign}1 step", "stock": stock,
                 "variant": VARIANT_MONO, "tune": params}
            )
    return specs


def _tune_key(tune_params: dict[str, float] | None) -> str:
    if tune_params is None:
        return ""
    clean = _clean_tune_params(tune_params)
    return ",".join(f"{k}={clean[k]}" for k in sorted(clean))


def grid_token(session: Session, raw: Path, spec: dict[str, Any]) -> str:
    """Cache token for one tile: hash of everything that changes the pixels."""
    stat = raw.stat()
    tune = spec.get("tune")
    if (
        tune is None
        and spec["variant"] == VARIANT_MONO
        and overlay_pp3(session.root()) is not None
    ):
        tune = load_tune(session.root())
    text = (
        f"{session.root()}|{raw.stem}|{stat.st_size}|{int(stat.st_mtime)}|"
        f"{spec['stock']}|{spec['variant']}|{_tune_key(tune)}|{RENDERER_VERSION}"
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def grid_frame(session: Session, stem: str) -> Path:
    """Resolve the one focused frame for a grid; unknown stem raises."""
    targets = _targets_for_stems(session, [stem])
    if len(targets) != 1:
        raise ValueError(f"stem {stem!r} matched {len(targets)} frames; want one")
    return targets[0]


def grid_tile_path(token: str) -> Path | None:
    """Cached tile file for a token (64 hex chars only, no filesystem paths)."""
    if not _TOKEN_RE.fullmatch(str(token or "")):
        return None
    path = grid_cache_dir() / f"{token}.jpg"
    return path if path.is_file() else None


def _downscale_tile(cfg: UserConfig, src: Path, dest: Path) -> None:
    """Shrink a rendered tile to display size; keep the render if no tool."""
    from . import thumbs

    if thumbs._resize_jpeg(cfg, src, dest, GRID_TILE_EDGE):
        return
    shutil.copyfile(src, dest)


def build_grid(
    cfg: UserConfig,
    session: Session,
    stem: str,
    mode: str,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Render one look-comparison grid for the focused frame into the cache.

    Writes only under the grid cache. Returns {"stem", "mode", "tiles"} with
    tiles [{label, token, stock, variant, tune}]; a cache hit skips the render.
    """
    raw = grid_frame(session, stem)
    specs = grid_tile_specs(session, mode)
    cache_dir = grid_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="render-", dir=str(cache_dir)))
    tiles: list[dict[str, Any]] = []
    try:
        for index, spec in enumerate(specs, start=1):
            token = grid_token(session, raw, spec)
            cache_file = cache_dir / f"{token}.jpg"
            if not (cache_file.is_file() and cache_file.stat().st_size > 0):
                stack = grade_stack(
                    session, spec["stock"], variant=spec["variant"],
                    tune_params=spec["tune"],
                )
                produced = rt.process(
                    inputs=[raw],
                    output_dir=work_dir / f"tile-{index}",
                    pp3_files=stack,
                    cli=cfg.tools.get("rawtherapee-cli"),
                    jpeg_quality=85,
                    fast=True,
                )
                if not produced or not produced[0].is_file():
                    raise RuntimeError(f"no render for tile {spec['label']!r}")
                tmp = cache_dir / f".{token}.tmp"
                _downscale_tile(cfg, produced[0], tmp)
                os.replace(tmp, cache_file)
            if progress_cb is not None:
                progress_cb(index, len(specs), "rendering grid tiles")
            tiles.append(
                {"label": spec["label"], "token": token,
                 "stock": spec["stock"], "variant": spec["variant"],
                 "tune": spec["tune"]}
            )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return {"stem": raw.stem, "mode": mode, "tiles": tiles}
