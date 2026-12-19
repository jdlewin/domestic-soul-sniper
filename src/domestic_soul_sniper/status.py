"""Session status reporting."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .backup import backup_locations, backup_state
from .session import Session, list_jpegs
from .sync import sync_state


def build_status(session: Session) -> dict[str, Any]:
    raws = session.list_raws()
    selects = session.select_stems()
    proofs = list_jpegs(session.proof_neutral_dir())
    live = session.output_counts()

    return {
        "name": session.name,
        "date": session.date,
        "path": session.path,
        "camera": session.camera,
        "stock": session.stock,
        "color_stock": session.color_stock,
        "variants": list(session.variant_dirs("graded")),
        "source": session.source,
        "keywords": session.keywords,
        "gps": session.gps,
        "strip_gps": session.strip_gps,
        "time_shift": session.time_shift,
        "stages": {
            "imported": session.stages.imported,
            "proofed": session.stages.proofed,
            "graded": session.stages.graded,
            "meta_applied": session.stages.meta_applied,
            "exported": session.stages.exported,
        },
        "counts": {
            **session.counts,
            "raw": len(raws),
            "proof_neutral": len(proofs),
            "selects": None if selects is None else len(selects),
            "rejects": len(session.reject_stems()),
            "grade_targets": len(session.grading_raws()),
            # graded / export_print / export_web keep the legacy meaning (frames
            # with an output); the _mono / _color keys are per-variant files.
            **live,
        },
        "selects_active": selects is not None,
        "sync": sync_state(session),
        "raw_backed_up": bool((session.raw_backup or {}).get("verified")),
        "raw_locations": backup_locations(session),
        "raw_backup": backup_state(session),
    }


def format_human(status: dict[str, Any]) -> str:
    stages = status["stages"]
    done = [k for k, v in stages.items() if v]
    pending = [k for k, v in stages.items() if not v]
    stock_line = f"camera:  {status['camera']}  stock: {status['stock']}"
    if status.get("color_stock"):
        stock_line += f"  color: {status['color_stock']}"
    lines = [
        f"session: {status['name']} ({status['date']})",
        f"path:    {status['path']}",
        stock_line,
        f"stages:  done=[{', '.join(done) or '—'}]  pending=[{', '.join(pending) or '—'}]",
        f"counts:  raw={status['counts'].get('raw')}  "
        f"proof={status['counts'].get('proof_neutral')}  "
        f"targets={status['counts'].get('grade_targets')}  "
        f"graded={status['counts'].get('graded')}  "
        f"print={status['counts'].get('export_print')}  "
        f"web={status['counts'].get('export_web')}",
    ]
    if status.get("color_stock"):
        c = status["counts"]
        lines.append(
            f"variants: graded mono={c.get('graded_mono')} color={c.get('graded_color')}  "
            f"print mono={c.get('export_print_mono')} color={c.get('export_print_color')}  "
            f"web mono={c.get('export_web_mono')} color={c.get('export_web_color')}"
        )
    if status.get("keywords"):
        lines.append(f"keywords: {', '.join(status['keywords'])}")
    if status.get("selects_active"):
        lines.append(f"selects:  active ({status['counts'].get('selects')} entries)")
    backup = status.get("raw_backup") or {}
    if status.get("raw_backed_up"):
        lines.append(
            f"raw backup: verified {backup.get('backed_up_at') or '—'} -> "
            f"{backup.get('nas') or '—'}"
        )
    elif backup.get("status") in ("pending", "failed"):
        lines.append(
            f"raw backup: {backup.get('status')} ({backup.get('error') or '—'}) — "
            "run 'photo sync push' to finish"
        )
    return "\n".join(lines)


def to_json(status: dict[str, Any]) -> str:
    return json.dumps(status, indent=2, sort_keys=False)
