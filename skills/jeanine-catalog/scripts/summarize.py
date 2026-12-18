#!/usr/bin/env python3
"""Turn `photo catalog … --json` output into plain-language sentences.

Usage:
    photo catalog months --sort bytes --json | summarize.py months -
    photo catalog report --source "Unprocessed Photos" --chunk 2020/03 --json \
        | summarize.py report -
    photo catalog scan-remote … --json | summarize.py scan -

Input modes: months | report | scan.  Reads JSON from the file given as
the second argument, or stdin when it is "-".  Output is plain text
suitable to read to a non-technical user.  Deterministic on purpose:
the agent should not do byte arithmetic itself.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def fmt_size(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f} GB"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    if n >= 1_000:
        return f"{n / 1_000:.1f} KB"
    return f"{n} bytes"


EXT_LABEL = {
    "jpg": "JPG photos",
    "jpeg": "JPEG photos",
    "heic": "iPhone HEIC photos",
    "raf": "Fuji RAW files",
    "cr2": "Canon RAW files",
    "nef": "Nikon RAW files",
    "dng": "DNG RAW files",
    "rw2": "Panasonic RAW files",
    "png": "PNG images",
    "mov": "videos (MOV)",
    "mp4": "videos (MP4)",
    "tif": "TIFF scans",
    "tiff": "TIFF scans",
}


def format_breakdown(by_format) -> str:
    """by_format: list[{extension, files}] or dict ext->count. Top 4 named."""
    if isinstance(by_format, dict):
        items = sorted(by_format.items(), key=lambda kv: -kv[1])
        pairs = [(ext, n) for ext, n in items]
    else:
        pairs = [(row["extension"], row["files"]) for row in by_format]
    if not pairs:
        return ""
    def label(ext: str) -> str:
        return EXT_LABEL.get(ext.lower(), ext.upper())
    top = pairs[:4]
    text = ", ".join(f"{n} {label(e).lower()}" for e, n in top)
    rest = sum(n for _, n in pairs[4:])
    if rest:
        text += f", and {rest} of other types"
    return text


def summarize_report(d: dict) -> str:
    t = d["totals"]
    chunk = d.get("chunk") or "this folder"
    parts = [f"I looked at {chunk}: {t['files']} items"]
    bits = []
    if t.get("images"):
        bits.append(f"{t['images']} photo" + ("s" if t["images"] != 1 else ""))
    if t.get("videos"):
        bits.append(f"{t['videos']} video" + ("s" if t["videos"] != 1 else ""))
    if t.get("other"):
        bits.append(f"{t['other']} other file" + ("s" if t["other"] != 1 else ""))
    if bits:
        parts.append(" (" + ", ".join(bits) + ")")
    parts.append(f", {fmt_size(t.get('all_bytes', t.get('bytes', 0)))} in total")
    breakdown = format_breakdown(d.get("by_format") or [])
    if breakdown:
        parts.append(f". Mostly {breakdown}")
    parts.append(". Nothing on the NAS was changed.")
    return "".join(parts)


def summarize_months(d: dict) -> str:
    t = d["totals"]
    lines = [
        f"The master list knows about {t['files']} items in {t['months']} "
        f"month folders, {fmt_size(t['bytes'])} altogether."
    ]
    for m in d.get("months") or []:
        line = (
            f"- {m['folder_month']}: {m['files']} items "
            f"({m['images']} photos), {fmt_size(m['bytes'])}"
        )
        breakdown = format_breakdown(m.get("by_format") or {})
        if breakdown:
            line += f" — {breakdown}"
        known = m.get("capture_known_files")
        total_files = m.get("files", 0)
        if known is not None and total_files and known < total_files:
            line += (
                f". Dates we can read from filenames: only {known} of "
                f"{total_files} — the rest get their camera dates later."
            )
        lines.append(line)
    return "\n".join(lines)


def summarize_scan(d: dict) -> str:
    if d.get("status") == "up_to_date":
        done = ", ".join(c["chunk_path"] for c in d.get("chunks") or [])
        return (
            f"Already in the master list — nothing new scanned. "
            f"Skipped (already known): {done}."
        )
    lines = []
    for c in d.get("chunks") or []:
        if c.get("status") == "skipped":
            lines.append(f"- {c['chunk_path']}: already in the master list, skipped.")
            continue
        bits = []
        if c.get("images"):
            bits.append(f"{c['images']} photo" + ("s" if c["images"] != 1 else ""))
        if c.get("videos"):
            bits.append(f"{c['videos']} video" + ("s" if c["videos"] != 1 else ""))
        if c.get("other_files"):
            bits.append(f"{c['other_files']} other file" + ("s" if c["other_files"] != 1 else ""))
        all_bytes = c.get("total_bytes", 0) + c.get("video_bytes", 0)
        seen = c.get("files_seen", 0)
        line = f"- Scanned {c['chunk_path']}: {seen} item" + ("s" if seen != 1 else "")
        if bits:
            line += " (" + ", ".join(bits) + ")"
        line += f", {fmt_size(all_bytes)}. Nothing in the folder was changed."
        skipped = c.get("skipped") or []
        if skipped:
            line += f" Skipped {len(skipped)} unreadable entr"
            line += "y." if len(skipped) == 1 else "ies."
        if c.get("stubs"):
            line += f" (Ignored {c['stubs']} NAS thumbnail copies.)"
        lines.append(line)
    t = d.get("totals") or {}
    if t.get("files_seen"):
        all_bytes = t.get("total_bytes", 0) + t.get("video_bytes", 0)
        lines.append(
            f"This run added {t['files_seen']} items "
            f"({fmt_size(all_bytes)}) to the master list."
        )
    return "\n".join(lines) if lines else "Scan finished; nothing new was found."


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("months", "report", "scan"):
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("usage: summarize.py <months|report|scan> <json-file|->", file=sys.stderr)
        return 2
    mode, src = argv[1], argv[2]
    raw = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
    data = json.loads(raw)
    fn = {"months": summarize_months, "report": summarize_report, "scan": summarize_scan}[mode]
    print(fn(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
