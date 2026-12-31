"""GSD-297: generated Markdown scoreboard snapshot of the whole library.

The scoreboard is a human-readable control surface: totals, an append-only
snapshot-history table, the top folder-months and a progress checklist.

It reads only the local catalog file.  No network, no Linear credentials, and
no clock reads in the render path: the same catalog plus the same history file
always gives byte-identical Markdown.  Publishing to Linear is a manual or
agent step documented in README.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .catalog import catalog_months, connect, folder_report
from .dupes import UNKNOWN_MONTH, duplicate_report

TOP_FOLDER_MONTHS = 20
TOP_FORMATS = 20
HISTORY_FILENAME = "docs/scoreboard-history.jsonl"


class ScoreboardError(Exception):
    """Raised when the scoreboard cannot be built or the history is invalid."""


def default_history_path() -> Path | None:
    """Repo history file next to the code checkout, or None when installed elsewhere."""
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file():
        return root / HISTORY_FILENAME
    return None


def resolve_history_path(path: str | Path | None) -> Path | None:
    if path is not None:
        return Path(path).expanduser()
    return default_history_path()


def _gb_text(n_bytes: int) -> str:
    return f"{n_bytes / 1_000_000_000:,.2f}"


def _count_text(value: int) -> str:
    return f"{int(value):,}"


def _valid_date(text: str) -> str:
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ScoreboardError(
            f"history date {text!r} is not YYYY-MM-DD"
        ) from exc


def load_history(path: str | Path | None) -> list[dict[str, Any]]:
    """Read the append-only JSONL history.  Dates must never go backwards."""
    if path is None:
        return []
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    previous: str | None = None
    for number, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScoreboardError(f"{p}:{number}: not valid JSON ({exc})") from exc
        if not isinstance(row, dict) or "date" not in row:
            raise ScoreboardError(f"{p}:{number}: history row needs a date field")
        day = _valid_date(str(row["date"]))
        if previous is not None and day < previous:
            raise ScoreboardError(
                f"{p}:{number}: date {day} is earlier than {previous}; history is append-only"
            )
        row["date"] = day
        previous = day
        rows.append(row)
    return rows


def append_history(path: str | Path, row: dict[str, Any]) -> dict[str, Any]:
    """Append one dated row to the JSONL history file, creating it if needed."""
    p = Path(path).expanduser()
    existing = load_history(p)
    day = _valid_date(str(row["date"]))
    if existing and day < existing[-1]["date"]:
        raise ScoreboardError(
            f"date {day} is earlier than the last history row {existing[-1]['date']}"
        )
    record = dict(row)
    record["date"] = day
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def _chunk_counts(db_path: Path, source: str | None = None) -> dict[str, int]:
    """Scan chunks completed / total, narrowed to one source when scoped."""
    conn = connect(db_path)
    try:
        if source is None:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM scan_chunks GROUP BY status"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM scan_chunks "
                "WHERE source = ? GROUP BY status",
                (source,),
            ).fetchall()
    finally:
        conn.close()
    counts = {str(row["status"]): int(row["n"]) for row in rows}
    return {"completed": counts.get("completed", 0), "total": sum(counts.values())}


def _scoped_file_counts(db_path: Path, source: str | None = None) -> dict[str, int]:
    """Hashed-file and sessionized-file counts, narrowed to one source when scoped."""
    sql = (
        "SELECT COALESCE(SUM(CASE WHEN sha256 IS NOT NULL THEN 1 ELSE 0 END), 0) AS hashed, "
        "COALESCE(SUM(CASE WHEN session_ref IS NOT NULL THEN 1 ELSE 0 END), 0) AS sessions "
        "FROM files"
    )
    conn = connect(db_path)
    try:
        if source is None:
            row = conn.execute(sql).fetchone()
        else:
            row = conn.execute(sql + " WHERE source = ?", (source,)).fetchone()
    finally:
        conn.close()
    return {
        "hashed_files": int(row["hashed"]),
        "session_files": int(row["sessions"]),
    }


def _reclaimed_counts(db_path: Path, source: str | None = None) -> dict[str, int]:
    """Rows a recorded delete marked gone: the real freed bytes so far (GSD-345)."""
    conn = connect(db_path)
    try:
        clause = "gone_at IS NOT NULL"
        params: list[Any] = []
        if source is not None:
            clause += " AND source = ?"
            params.append(source)
        row = conn.execute(
            f"SELECT COUNT(*) AS files, COALESCE(SUM(size_bytes), 0) AS bytes "
            f"FROM files WHERE {clause}",
            params,
        ).fetchone()
        return {"files": int(row["files"]), "bytes": int(row["bytes"])}
    finally:
        conn.close()


def build_snapshot(
    db_path: str | Path | None = None,
    *,
    source: str | None = None,
    history_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect every number the scoreboard shows, straight from the catalog."""
    report = folder_report(db_path, source=source)
    if not report["initialized"]:
        raise ScoreboardError(
            f"catalog is not initialized at {report['path']} "
            "(run `photo catalog init`)"
        )
    totals = report["totals"]
    months_payload = catalog_months(db_path, source=source, sort="bytes")
    dupes = duplicate_report(db_path, source=source)
    db_file = Path(report["path"])
    chunks = _chunk_counts(db_file, source=source)
    file_counts = _scoped_file_counts(db_file, source=source)
    reclaimed = _reclaimed_counts(db_file, source=source)

    by_format = sorted(
        report["by_format"],
        key=lambda row: (-row["bytes"], -row["files"], row["extension"]),
    )
    top_formats = by_format[:TOP_FORMATS]
    rest_formats = by_format[TOP_FORMATS:]
    rest = (
        {
            "extension": "(other formats)",
            "files": sum(row["files"] for row in rest_formats),
            "bytes": sum(row["bytes"] for row in rest_formats),
        }
        if rest_formats
        else None
    )

    dupes_by_month: dict[tuple[str, str, str], int] = {
        (entry["source"], entry["folder"], entry["folder_month"]): int(
            entry["reclaimable_bytes"]
        )
        for entry in dupes["months"]
    }
    months = months_payload["months"]

    def _top_month_rows(ordered: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for month in ordered[:TOP_FOLDER_MONTHS]:
            label = month["folder_month"]
            # The month label alone is not unique (2014-03 exists in several
            # folders), so reclaimable bytes are keyed by (source, folder, label).
            dupes_key = (month["source"], month["folder"], label or UNKNOWN_MONTH)
            rows.append(
                {
                    "folder_month": label,
                    "folder": month["folder"],
                    "source": month["source"],
                    "files": int(month["files"]),
                    "images": int(month["images"]),
                    "bytes": int(month["bytes"]),
                    "reclaimable_bytes": int(dupes_by_month.get(dupes_key, 0)),
                }
            )
        return rows

    by_bytes = _top_month_rows(months)
    by_count = _top_month_rows(
        sorted(months, key=lambda m: (-m["images"], m["folder_month"] or "", m["folder"]))
    )

    hashed_files = int(file_counts["hashed_files"])
    dupes_totals = dupes["totals"]
    candidate_files = int(dupes_totals["candidate_files"])
    candidates_hashed = int(dupes_totals["candidates_hashed"])

    return {
        "scope": {"source": source},
        "totals": {
            "files": int(totals["files"]),
            "bytes": int(totals["all_bytes"]),
            "images": int(totals["images"]),
            "videos": int(totals["videos"]),
            "other": int(totals["other"]),
            "stubs": int(totals["stubs"]),
            "folder_months": int(months_payload["totals"]["months"]),
        },
        "by_format": top_formats,
        "by_format_rest": rest,
        "by_format_total": len(by_format),
        "history": load_history(history_path),
        "top_by_bytes": by_bytes,
        "top_by_count": by_count,
        "dupes": {
            "candidate_files": candidate_files,
            "candidates_hashed": candidates_hashed,
            "exact_groups": int(dupes_totals["exact_groups"]),
            "reclaimable_bytes": int(dupes_totals["reclaimable_bytes"]),
        },
        "reclaimed": {
            "files": reclaimed["files"],
            "bytes": reclaimed["bytes"],
            "gb": round(reclaimed["bytes"] / 1_000_000_000, 3),
        },
        "chunks": chunks,
        "counts": {
            "hashed_files": hashed_files,
            "session_files": int(file_counts["session_files"]),
        },
    }


def history_row_from_snapshot(
    snapshot: dict[str, Any], day: str, *, gb_freed: float | None = None
) -> dict[str, Any]:
    """One history row for the state the snapshot measured.

    ``gb_freed`` is the real freed space for this snapshot; when omitted it
    comes from the catalog's reclaim tombstones (``gone_at`` rows), so a
    recorded delete shows up here without a person retyping the number.
    """
    if gb_freed is None:
        gb_freed = float((snapshot.get("reclaimed") or {}).get("gb", 0.0))
    totals = snapshot["totals"]
    chunks = snapshot["chunks"]
    dupes = snapshot["dupes"]
    inventoried_pct = (
        round(100.0 * chunks["completed"] / chunks["total"], 1)
        if chunks["total"]
        else 0.0
    )
    hashed_all = (
        dupes["candidate_files"] > 0
        and dupes["candidates_hashed"] >= dupes["candidate_files"]
    )
    return {
        "date": _valid_date(day),
        "inventoried_pct": inventoried_pct,
        "hashed_candidates": dupes["candidates_hashed"],
        "candidate_files": dupes["candidate_files"],
        "duplicate_gb": (
            round(dupes["reclaimable_bytes"] / 1_000_000_000, 3) if hashed_all else None
        ),
        "duplicate_partial_gb": (
            None
            if hashed_all
            else round(dupes["reclaimable_bytes"] / 1_000_000_000, 3)
        ),
        "gb_freed": round(float(gb_freed), 3),
        "files": totals["files"],
        "library_gb": round(totals["bytes"] / 1_000_000_000, 3),
    }


def _history_cells(
    row: dict[str, Any],
    prev: dict[str, Any] | None = None,
    library_gb_fallback: float | None = None,
) -> list[str]:
    day = str(row.get("date", ""))
    batch = row.get("batch")
    snapshot_text = f"{day} · {batch}" if batch else day
    hashed = int(row.get("hashed_candidates", 0) or 0)
    prev_hashed = int((prev or {}).get("hashed_candidates", 0) or 0)
    batch_hashed = max(0, hashed - prev_hashed)
    candidate_files = int(row.get("candidate_files", 0) or 0)
    hashed_text = (
        f"{hashed:,} / {candidate_files:,}" if candidate_files else f"{hashed:,}"
    )
    duplicate_gb = row.get("duplicate_gb")
    partial_gb = row.get("duplicate_partial_gb")
    if duplicate_gb is not None:
        duplicate_text = f"{float(duplicate_gb):,.2f} GB"
        dup_value = float(duplicate_gb)
    elif partial_gb is not None:
        duplicate_text = f"{float(partial_gb):,.2f} GB so far"
        dup_value = float(partial_gb)
    else:
        duplicate_text = "not yet measured"
        dup_value = None
    library_gb = row.get("library_gb") or library_gb_fallback
    if dup_value is None or not library_gb:
        pct_lib_text = "not yet measured"
    else:
        pct_lib_text = f"{100.0 * dup_value / float(library_gb):.2f}%"
    freed = row.get("gb_freed")
    freed_text = "not tracked" if freed is None else f"{float(freed):,.2f} GB"
    return [
        snapshot_text,
        f"{batch_hashed:,}",
        hashed_text,
        duplicate_text,
        pct_lib_text,
        freed_text,
    ]


def render_markdown(snapshot: dict[str, Any]) -> str:
    """Render the snapshot as the Markdown that goes into the Linear document."""
    totals = snapshot["totals"]
    chunks = snapshot["chunks"]
    dupes = snapshot["dupes"]
    source = snapshot["scope"]["source"]

    lines: list[str] = [
        "# Library master list — NAS inventory and cleanup",
        "",
        "A generated snapshot of the photo catalog.",
        "Regenerate it with `photo catalog report --out report.md`; do not edit it by hand.",
        "",
    ]
    if source:
        lines.append(f"Scope: source `{source}`.")
    else:
        lines.append("Scope: whole catalog (all sources).")
    lines.append("")

    lines += [
        "## Snapshot history",
        "",
        (
            "Append-only: one row per published snapshot, newest first. "
            "'Hashed this batch' is the increase since the previous row; "
            "'% of total library' is confirmed duplicate GB ÷ total library GB."
        ),
        "",
        "| snapshot | hashed this batch | hashed candidates | duplicate GB confirmed | % of total library | GB freed |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if snapshot["history"]:
        prev_row: dict[str, Any] | None = None
        library_gb_now = totals["bytes"] / 1_000_000_000
        rendered: list[str] = []
        for row in snapshot["history"]:
            cells = _history_cells(row, prev_row, library_gb_now)
            rendered.append("| " + " | ".join(cells) + " |")
            prev_row = row
        lines += reversed(rendered)
    else:
        lines.append("| (no rows yet) | — | — | — | — | — |")
    lines.append("")

    lines += [
        "## Totals",
        "",
        "| measure | value |",
        "| --- | ---: |",
        f"| files | {_count_text(totals['files'])} |",
        f"| GB | {_gb_text(totals['bytes'])} |",
        (
            f"| GB freed so far | {_gb_text(snapshot['reclaimed']['bytes'])} |"
        ),
        f"| images | {_count_text(totals['images'])} |",
        f"| videos | {_count_text(totals['videos'])} |",
        f"| other files | {_count_text(totals['other'])} |",
        f"| folder-months | {_count_text(totals['folder_months'])} |",
        "",
        "### By format",
        "",
    ]
    total_formats = snapshot["by_format_total"]
    if snapshot["by_format_rest"] is not None:
        lines.append(
            f"Top {TOP_FORMATS} of {total_formats} formats by size; the rest are summed in the last row."
        )
    else:
        lines.append(f"All {total_formats} formats by size.")
    lines += [
        "",
        "| format | files | GB |",
        "| --- | ---: | ---: |",
    ]
    for row in snapshot["by_format"]:
        lines.append(
            f"| {row['extension']} | {_count_text(row['files'])} | {_gb_text(row['bytes'])} |"
        )
    rest = snapshot["by_format_rest"]
    if rest is not None:
        lines.append(
            f"| {rest['extension']} | {_count_text(rest['files'])} | {_gb_text(rest['bytes'])} |"
        )
    lines.append("")

    if dupes["candidate_files"] == 0:
        dupes_note = "No duplicate candidates found yet."
    elif dupes["candidates_hashed"] >= dupes["candidate_files"]:
        dupes_note = (
            "Duplicate-reclaimable GB counts confirmed sha256 matches "
            f"(all {_count_text(dupes['candidate_files'])} candidate files hashed)."
        )
    else:
        dupes_note = (
            "Duplicate-reclaimable GB counts confirmed sha256 matches only "
            f"({_count_text(dupes['candidates_hashed'])} of "
            f"{_count_text(dupes['candidate_files'])} candidate files hashed so far), "
            "so treat it as a floor."
        )

    header = [
        "| folder-month | source | folder | files | images | GB | duplicate-reclaimable GB |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]

    def _month_row(month: dict[str, Any]) -> str:
        label = month["folder_month"] or "(unknown month)"
        return (
            f"| {label} | {month['source']} | {month['folder']} | "
            f"{_count_text(month['files'])} | {_count_text(month['images'])} | "
            f"{_gb_text(month['bytes'])} | {_gb_text(month['reclaimable_bytes'])} |"
        )

    lines += [f"## Top {TOP_FOLDER_MONTHS} folder-months by size", "", dupes_note, ""]
    lines += header
    for month in snapshot["top_by_bytes"]:
        lines.append(_month_row(month))
    lines.append("")

    lines += [f"## Top {TOP_FOLDER_MONTHS} folder-months by image count", ""]
    lines += header
    for month in snapshot["top_by_count"]:
        lines.append(_month_row(month))
    lines.append("")

    files = totals["files"]
    groups = dupes["exact_groups"]
    groups_text = f"{_count_text(groups)} exact duplicate {'group' if groups == 1 else 'groups'} found"
    invented_done = chunks["total"] > 0 and chunks["completed"] >= chunks["total"]
    hashed_done = (
        dupes["candidate_files"] > 0
        and dupes["candidates_hashed"] >= dupes["candidate_files"]
    )
    session_files = snapshot["counts"]["session_files"]
    sessionized_done = files > 0 and session_files >= files
    lines += [
        "## Progress",
        "",
        (
            f"- [{'x' if invented_done else ' '}] Inventoried — {_count_text(files)} files in the catalog, "
            f"{_count_text(chunks['completed'])} of {_count_text(chunks['total'])} scan chunks completed."
        ),
        (
            f"- [{'x' if hashed_done else ' '}] Hashed — {_count_text(dupes['candidates_hashed'])} of "
            f"{_count_text(dupes['candidate_files'])} duplicate-candidate files have a fingerprint "
            f"({groups_text})."
        ),
        (
            f"- [{'x' if sessionized_done else ' '}] Sessionized — {_count_text(session_files)} files "
            "linked to a session."
        ),
        "- [ ] Culled — not tracked in the catalog yet.",
        "- [ ] Exported — not tracked in the catalog yet.",
        "- [ ] Purged — not tracked in the catalog yet; nothing has been deleted.",
        "",
        "Nothing in this report moves, renames, tags or deletes an original.",
        "",
    ]
    return "\n".join(lines)


def write_report(
    db_path: str | Path | None,
    out_path: str | Path,
    *,
    source: str | None = None,
    history_path: str | Path | None = None,
    append_history_day: str | None = None,
    gb_freed: float | None = None,
) -> dict[str, Any]:
    """Build the snapshot, optionally append a history row, and write the Markdown."""
    resolved_history = resolve_history_path(history_path)
    snapshot = build_snapshot(db_path, source=source, history_path=resolved_history)
    appended: dict[str, Any] | None = None
    if append_history_day is not None:
        if resolved_history is None:
            raise ScoreboardError("no history file: pass --history PATH or use a checkout")
        appended = append_history(
            resolved_history,
            history_row_from_snapshot(snapshot, append_history_day, gb_freed=gb_freed),
        )
        snapshot["history"] = snapshot["history"] + [appended]
    markdown = render_markdown(snapshot)
    target = Path(out_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(markdown, encoding="utf-8")
    return {
        "out": str(target),
        "bytes": len(markdown.encode("utf-8")),
        "history": str(resolved_history) if resolved_history else None,
        "history_rows": len(snapshot["history"]),
        "appended": appended,
        "snapshot": snapshot,
        "markdown": markdown,
    }
