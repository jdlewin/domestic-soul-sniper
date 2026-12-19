"""ACROS (and future stock) grading."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .config import UserConfig
from .engines import rawtherapee as rt
from .paths import recipe_pp3
from .session import Session, save_session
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


def run_grade(
    cfg: UserConfig,
    session: Session,
    stock: str | None = None,
    stems: list[str] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Session:
    stock = (stock or cfg.default_stock or "acros").lower()
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}")

    if stems is None:
        # The grade pass is the contact sheet for visual comparison: include
        # picks and undecided frames, excluding only explicit rejects.
        targets = session.grading_raws()
    else:
        targets = _targets_for_stems(session, stems)
    if not targets:
        raise FileNotFoundError(
            f"No target RAFs (raw empty or selects matched nothing) in {session.root()}"
        )

    out_dir = session.graded_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    base = recipe_pp3("base-neutral-xe3")
    look = recipe_pp3(stock)
    pp3_stack = [base, look]
    tune = overlay_pp3(session.root())
    if tune is not None:
        pp3_stack.append(tune)
    cli = cfg.tools.get("rawtherapee-cli")

    produced = rt.process(
        inputs=targets,
        output_dir=out_dir,
        pp3_files=pp3_stack,
        cli=cli,
        jpeg_quality=95,
        fast=False,
        log_path=session.logs_dir() / f"grade-{stock}.log",
        progress=(lambda done, total: progress_cb(done, total, "grading frames")) if progress_cb else None,
    )

    session.stock = stock
    session.counts["last_graded"] = len(produced)
    if stems is None:
        session.counts["graded"] = len(produced)
        session.counts["grade_targets"] = len(targets)
    else:
        # A partial regrade must not make the session look only partially graded.
        session.counts["graded"] = len(list(out_dir.glob("*.jpg"))) + len(
            list(out_dir.glob("*.JPG"))
        )
    session.stages.graded = True
    save_session(session)
    return session


def run_preview(
    cfg: UserConfig, session: Session, stems: list[str], stock: str | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[str]:
    """Grade specific stems (by full or short stem) with current tune stack.

    Returns output filenames in graded/. Does not alter selects/stages counts
    except marking graded=True. Used by web UI tune previews.
    """
    stock = (stock or session.stock or cfg.default_stock or "acros").lower()
    if stock not in KNOWN_STOCKS:
        raise ValueError(f"Unknown stock {stock!r}; known: {', '.join(KNOWN_STOCKS)}")
    targets = _targets_for_stems(session, stems)

    base = recipe_pp3("base-neutral-xe3")
    look = recipe_pp3(stock)
    pp3_stack = [base, look]
    tune = overlay_pp3(session.root())
    if tune is not None:
        pp3_stack.append(tune)
    out_dir = session.graded_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    produced = rt.process(
        inputs=targets,
        output_dir=out_dir,
        pp3_files=pp3_stack,
        cli=cfg.tools.get("rawtherapee-cli"),
        jpeg_quality=85,
        fast=True,
        log_path=session.logs_dir() / "grade-preview.log",
        chunk_size=5,
        progress=(lambda done, total: progress_cb(done, total, "rendering grading previews")) if progress_cb else None,
    )
    session.stock = stock
    session.stages.graded = True
    session.counts["graded"] = len(list(out_dir.glob("*.jpg"))) + len(
        list(out_dir.glob("*.JPG"))
    )
    save_session(session)
    return [p.name for p in produced]
