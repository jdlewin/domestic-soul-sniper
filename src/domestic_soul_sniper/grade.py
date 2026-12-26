"""Mono (ACROS and friends) and color stock grading, one variant per look."""

from __future__ import annotations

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
from .tune import overlay_pp3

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


def grade_stack(session: Session, stock: str, *, variant: str) -> list[Path]:
    """PP3 stack for one grade variant.

    Mono: base + mono stock + the session tune.pp3 overlay (tune.yaml was tuned
    against Acros proofs). Color: base + color stock only. The tune overlay is
    deliberately mono-only (GSD-308 decision) so Acros tuning cannot skew the
    color look.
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
