"""On This Day home view over the catalog (GSD-302).

The landing view answers one question: what was captured on today's
month-day, across every year in the catalog?  It is deliberately built from
the catalog only (plus the archive root and a local proxy cache), so it works
from any machine holding the catalog and an SSH path to the NAS.

Each frame carries:

- ``state``: ``finished`` (exported JPEG in its session), ``in_session``
  (linked to a session that exists on disk, not exported yet),
  ``needs_date_fix`` (date is a guess: folder month or low confidence), or
  ``backlog`` (untouched and its date is trusted).
- ``preview``: whether a local image is already on this machine (an export,
  a session proof, or a file in the proxy cache) or whether it must be pulled
  from the NAS.
- ``links``: click-through targets.  Never a dead end: a frame opens its
  export, its session cull view, or the neighbour-day strip around its date.

Coverage numbers (share of catalog dated, share with a trusted date, share of
scan chunks completed) and an explicit ``years`` list (with ``gaps`` for years
that were never scanned, or months that were never scanned) keep partial
coverage visible instead of hiding it behind an empty page.
"""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import yaml

from .catalog import (
    _inspect,
    catalog_on_this_day,
    connect,
    default_catalog_path,
    normalize_month_day,
)
from .dates import (
    SQL_RESOLVED_DT,
    SQL_RESOLVED_SOURCE,
    sql_trusted_condition,
)
from .session import SESSION_FILENAME, Session, load_session
from .thumbs import LARGE_EDGE as THUMB_LARGE_EDGE
from .thumbs import thumb_url

FRAME_STATES = ("finished", "in_session", "needs_date_fix", "backlog")

STATE_LABELS = {
    "finished": "finished",
    "in_session": "in session",
    "needs_date_fix": "needs date fix",
    "backlog": "untouched backlog",
}

PREVIEW_LABELS = {
    "export": "local export",
    "session_proof": "local proof",
    "local_proxy": "local proxy",
    "nas_pull": "pull from NAS",
}

JPEG_SUFFIXES = (".jpg", ".jpeg")

#: How long a session index built for one archive root is reused by
#: ``resolve_preview_file`` (the /preview route asks per single image).
SESSION_INDEX_TTL = 30.0
_SESSION_INDEX_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def default_month_day(today: date | None = None) -> str:
    """Today's calendar day as MM-DD (local time)."""
    day = today or date.today()
    return f"{day.month:02d}-{day.day:02d}"


def _pct(part: int, whole: int) -> float:
    if whole <= 0:
        return 0.0
    return round(100.0 * part / whole, 1)


# ---------------------------------------------------------------------------
# Local assets: sessions under the archive root, proxies under proxy_root
# ---------------------------------------------------------------------------


def _index_jpegs(directory: Path, suffixes: tuple[str, ...] = ()) -> dict[str, Path]:
    """Map stem -> JPEG path for one session view directory."""
    out: dict[str, Path] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in JPEG_SUFFIXES:
            continue
        stem = path.stem
        for suffix in suffixes:
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        out.setdefault(stem, path)
    return out


def _index_exports(session: Session) -> dict[str, Path]:
    """Stem -> export JPEG for one session, across every variant folder.

    Dual-variant sessions keep their exports in ``export/print/mono``,
    ``export/print/color``, ``export/web/mono`` and ``export/web/color``;
    legacy single-stock sessions stay flat.
    ``variant_dirs`` answers both, and the flat folders are scanned too so a
    session mid-migration still counts as finished.  Web is indexed after
    print, so the web copy wins when a frame has both.
    """
    exports: dict[str, Path] = {}
    for kind, suffixes in (("print", ("_print",)), ("web", ("_web",))):
        directories = list(session.variant_dirs(kind).values())
        flat = (
            session.export_print_dir() if kind == "print" else session.export_web_dir()
        )
        if flat not in directories:
            directories.append(flat)
        for directory in directories:
            exports.update(_index_jpegs(directory, suffixes))
    return exports


def _load_session_or_none(directory: Path) -> Session | None:
    """Load one session, returning None when its manifest is unreadable."""
    try:
        return load_session(directory)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return None


def build_session_index(archive_root: str | Path | None) -> dict[str, dict[str, Any]]:
    """Index every session under the archive root by resolved session path.

    Each entry holds the loaded session plus stem -> file maps for its export
    JPEGs and neutral proofs, so one pass answers "is this frame finished?"
    for every frame on screen.
    """
    index: dict[str, dict[str, Any]] = {}
    if not archive_root:
        return index
    root = Path(archive_root).expanduser()
    if not root.is_dir():
        return index
    for yml in sorted(root.rglob(SESSION_FILENAME)):
        session = _load_session_or_none(yml.parent)
        if session is None:
            # A half-written session.yaml must not take down the home view.
            continue
        key = str(yml.parent.resolve())
        exports = _index_exports(session)
        index[key] = {
            "session": session,
            "path": key,
            "exports": exports,
            "proofs": _index_jpegs(session.proof_neutral_dir()),
        }
    return index


def cached_session_index(
    archive_root: str | Path | None,
    *,
    ttl: float = SESSION_INDEX_TTL,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Session index reused across requests for ``ttl`` seconds.

    ``GET /preview`` resolves one image per request, so without this every
    thumbnail re-scanned every session folder.  A short TTL keeps the scan
    count at one per burst while still noticing a freshly exported session.
    """
    if not archive_root:
        return {}
    key = str(archive_root)
    stamp = time.monotonic() if now is None else now
    hit = _SESSION_INDEX_CACHE.get(key)
    if hit is not None and stamp - hit[0] < ttl:
        return hit[1]
    index = build_session_index(archive_root)
    _SESSION_INDEX_CACHE[key] = (stamp, index)
    return index


def clear_session_index_cache() -> None:
    """Drop the cached session indexes (tests and long-lived processes)."""
    _SESSION_INDEX_CACHE.clear()


def _session_key(ref: str | None, archive_root: str | Path | None) -> str | None:
    if not ref:
        return None
    path = Path(str(ref)).expanduser()
    if not path.is_absolute() and archive_root:
        path = Path(archive_root).expanduser() / path
    return str(path.resolve())


def proxy_path_for(
    proxy_root: str | Path | None, source: str, relative_path: str
) -> Path | None:
    """Local proxy image for a catalog frame, or None when none is present.

    Convention: ``<proxy_root>/<source>/<relative_path with .jpg>`` (the
    source-scoped form).  The source-less form is accepted too so a flat
    cache works.
    """
    if not proxy_root:
        return None
    root = Path(proxy_root).expanduser()
    rel = Path(relative_path)
    candidates = (
        root / source / rel.with_suffix(".jpg"),
        root / source / rel,
        root / rel.with_suffix(".jpg"),
        root / rel,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Per-frame state, preview availability and click-through
# ---------------------------------------------------------------------------


def _frame_view(
    frame: dict[str, Any],
    *,
    index: dict[str, dict[str, Any]],
    archive_root: str | Path | None,
    proxy_root: str | Path | None,
) -> dict[str, Any]:
    filename = frame.get("filename") or Path(frame["relative_path"]).name
    stem = Path(filename).stem
    key = _session_key(frame.get("session_ref"), archive_root)
    session_entry = index.get(key) if key else None
    export_path = session_entry["exports"].get(stem) if session_entry else None
    proof_path = session_entry["proofs"].get(stem) if session_entry else None
    proxy_file = proxy_path_for(proxy_root, frame["source"], frame["relative_path"])

    if export_path is not None:
        state = "finished"
    elif session_entry is not None:
        state = "in_session"
    elif not frame.get("date_trusted"):
        state = "needs_date_fix"
    else:
        state = "backlog"

    if export_path is not None:
        preview_kind, preview_path = "export", export_path
    elif proof_path is not None:
        preview_kind, preview_path = "session_proof", proof_path
    elif proxy_file is not None:
        preview_kind, preview_path = "local_proxy", proxy_file
    else:
        preview_kind, preview_path = "nas_pull", None

    day = (frame.get("dt") or "")[:10]
    row_query = urlencode({"source": frame["source"], "path": frame["relative_path"]})
    links = {
        "strip": f"/strip?day={quote(day)}&frame={quote(frame['relative_path'])}",
        "session": (
            f"/?session={quote(session_entry['path'])}" if session_entry else None
        ),
        "preview": f"/preview?{row_query}" if preview_path is not None else None,
        "export": f"/preview?{row_query}" if export_path is not None else None,
        # Catalog-row thumbnail (GSD-320): works even when no local preview
        # exists, pulling the original read-only from the NAS on a cache miss.
        "thumb": thumb_url(frame["source"], frame["relative_path"]),
        "thumb_large": thumb_url(
            frame["source"], frame["relative_path"], edge=THUMB_LARGE_EDGE
        ),
    }

    return {
        **frame,
        "state": state,
        "state_label": STATE_LABELS[state],
        "session_path": session_entry["path"] if session_entry else None,
        "session_exists": session_entry is not None,
        "export_path": str(export_path) if export_path is not None else None,
        "preview": {
            "available": preview_path is not None,
            "kind": preview_kind,
            "label": PREVIEW_LABELS[preview_kind],
            "path": str(preview_path) if preview_path is not None else None,
        },
        "links": links,
    }


# ---------------------------------------------------------------------------
# Inventory coverage (how much of the catalog we actually know about)
# ---------------------------------------------------------------------------


def _empty_coverage(source: str | None) -> dict[str, Any]:
    return {
        "initialized": False,
        "schema_version": None,
        "source": source,
        "catalog_files": 0,
        "dated_files": 0,
        "trusted_date_files": 0,
        "dated_pct": 0.0,
        "trusted_date_pct": 0.0,
        "chunks_total": 0,
        "chunks_completed": 0,
        "chunks_pct": None,
        "year_min": None,
        "year_max": None,
        "by_year": [],
        "partial": True,
    }


def catalog_coverage(
    path: str | Path | None = None, *, source: str | None = None
) -> dict[str, Any]:
    """Coverage of the catalog: dated share, trusted-date share, scanned chunks.

    ``by_year`` lists every year present in the catalog with the months that
    were scanned, so a month-day view can say "this month was never scanned
    for that year" instead of showing a silent empty year.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return _empty_coverage(source)

    conn = connect(db_path)
    try:
        sub = f"""
            SELECT source, folder_year,
                   {SQL_RESOLVED_DT} AS resolved_dt,
                   {SQL_RESOLVED_SOURCE} AS resolved_source
            FROM files WHERE is_stub = 0
        """
        trusted = sql_trusted_condition("resolved_dt", "resolved_source")
        source_where = "WHERE source = ?" if source is not None else ""
        source_params: list[Any] = [source] if source is not None else []

        totals = conn.execute(
            f"""
            SELECT COUNT(*) AS files,
                   COALESCE(SUM(CASE WHEN resolved_dt IS NOT NULL AND resolved_dt != ''
                       THEN 1 ELSE 0 END), 0) AS dated,
                   COALESCE(SUM(CASE WHEN {trusted} THEN 1 ELSE 0 END), 0) AS trusted
            FROM ({sub}) {source_where}
            """,
            source_params,
        ).fetchone()
        files = int(totals["files"])
        dated = int(totals["dated"])
        trusted_files = int(totals["trusted"])

        year_rows = conn.execute(
            f"""
            SELECT COALESCE(substr(resolved_dt, 1, 4), CAST(folder_year AS TEXT)) AS year,
                   substr(resolved_dt, 6, 2) AS month,
                   COUNT(*) AS files
            FROM ({sub}) {source_where}
            GROUP BY year, month
            ORDER BY year, month
            """,
            source_params,
        ).fetchall()
        buckets: dict[int, dict[str, Any]] = {}
        for row in year_rows:
            raw_year = row["year"]
            if raw_year is None or not str(raw_year).isdigit():
                continue
            year = int(raw_year)
            entry = buckets.setdefault(
                year, {"year": year, "files": 0, "dated_files": 0, "months": {}}
            )
            count = int(row["files"])
            entry["files"] += count
            month = row["month"]
            if month:
                entry["dated_files"] += count
                entry["months"][month] = entry["months"].get(month, 0) + count
        by_year = [buckets[year] for year in sorted(buckets)]

        chunk_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM scan_chunks GROUP BY status"
        ).fetchall()
        chunk_counts = {row["status"]: int(row["n"]) for row in chunk_rows}
        chunks_total = sum(chunk_counts.values())
        chunks_completed = chunk_counts.get("completed", 0)
        chunks_pct = (
            _pct(chunks_completed, chunks_total) if chunks_total else None
        )

        return {
            "initialized": True,
            "schema_version": version,
            "source": source,
            "catalog_files": files,
            "dated_files": dated,
            "trusted_date_files": trusted_files,
            "dated_pct": _pct(dated, files),
            "trusted_date_pct": _pct(trusted_files, files),
            "chunks_total": chunks_total,
            "chunks_completed": chunks_completed,
            "chunks_pct": chunks_pct,
            "year_min": by_year[0]["year"] if by_year else None,
            "year_max": by_year[-1]["year"] if by_year else None,
            "by_year": by_year,
            "partial": bool(
                trusted_files < files
                or dated < files
                or (chunks_pct is not None and chunks_pct < 100.0)
            ),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The home view payload
# ---------------------------------------------------------------------------


def build_on_this_day_home(
    path: str | Path | None = None,
    *,
    month_day: str | None = None,
    source: str | None = None,
    archive_root: str | Path | None = None,
    proxy_root: str | Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Full On This Day landing payload for one calendar day (MM-DD).

    Defaults to today's month-day when ``month_day`` is omitted.  Every year
    between the first and last year in the catalog appears in ``years`` so
    empty years read as coverage gaps, not silence.
    """
    month_day = normalize_month_day(month_day or default_month_day(today))
    otd = catalog_on_this_day(path, month_day=month_day, source=source)
    coverage = catalog_coverage(path, source=source)
    if not otd["initialized"]:
        return {
            **otd,
            "frames": [],
            "years": [],
            "gaps": [],
            "state_counts": {state: 0 for state in FRAME_STATES},
            "coverage": coverage,
        }

    session_index = build_session_index(archive_root)
    frames: list[dict[str, Any]] = []
    for group in otd["groups"]:
        group["frames"] = [
            _frame_view(
                frame,
                index=session_index,
                archive_root=archive_root,
                proxy_root=proxy_root,
            )
            for frame in group["frames"]
        ]
        frames.extend(group["frames"])

    state_counts = {state: 0 for state in FRAME_STATES}
    for frame in frames:
        state_counts[frame["state"]] += 1

    coverage_by_year = {
        entry["year"]: entry
        for entry in coverage["by_year"]
        if entry.get("year") is not None
    }
    frame_years = {int(frame["dt"][:4]) for frame in frames if frame.get("dt")}
    known_years = list(coverage_by_year) + sorted(frame_years)
    month = month_day[:2]
    years: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    if known_years:
        for year in range(min(known_years), max(known_years) + 1):
            entry = coverage_by_year.get(year)
            year_frames = [
                frame for frame in frames if frame.get("dt", "")[:4] == str(year)
            ]
            month_scanned = bool(entry and month in entry["months"])
            year_scanned = entry is not None
            if year_frames:
                status = "frames"
            elif month_scanned:
                status = "no_frames"
            elif year_scanned:
                status = "month_not_scanned"
            else:
                status = "year_not_in_catalog"
            if status in ("month_not_scanned", "year_not_in_catalog"):
                gaps.append({"year": year, "reason": status})
            years.append(
                {
                    "year": year,
                    "status": status,
                    "frames": year_frames,
                    "frame_count": len(year_frames),
                    "month_scanned": month_scanned,
                    "year_scanned": year_scanned,
                    "files_in_year": entry["files"] if entry else 0,
                    "files_in_month": entry["months"].get(month, 0) if entry else 0,
                    "months_scanned": sorted(entry["months"]) if entry else [],
                }
            )

    return {
        **otd,
        "frames": frames,
        "years": years,
        "gaps": gaps,
        "state_counts": state_counts,
        "coverage": coverage,
    }


def resolve_preview_file(
    path: str | Path | None = None,
    *,
    source: str,
    relative_path: str,
    archive_root: str | Path | None = None,
    proxy_root: str | Path | None = None,
    index: dict[str, dict[str, Any]] | None = None,
) -> Path | None:
    """Local image for one catalog frame (export, proof or proxy), else None.

    Pass ``index`` when the caller already built a session index; otherwise a
    cached one is used so one preview request does not rescan every session.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return None
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT source, relative_path, filename, session_ref FROM files "
            "WHERE source = ? AND relative_path = ?",
            (source, relative_path),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    view = _frame_view(
        {
            "source": row["source"],
            "relative_path": row["relative_path"],
            "filename": row["filename"],
            "session_ref": row["session_ref"],
            "dt": "",
            "date_trusted": True,
        },
        index=index if index is not None else cached_session_index(archive_root),
        archive_root=archive_root,
        proxy_root=proxy_root,
    )
    preview_path = view["preview"]["path"]
    return Path(preview_path) if preview_path else None


def format_home_human(payload: dict[str, Any]) -> str:
    """Plain-text rendering of the On This Day home payload."""
    if not payload["initialized"]:
        return (
            f"catalog:  {payload['path']}\n"
            "on-this-day: not initialized (run `photo catalog init`)\n"
        )
    cov = payload["coverage"]
    counts = payload["state_counts"]
    chunk_text = (
        f"chunks={cov['chunks_completed']}/{cov['chunks_total']} ({cov['chunks_pct']:.1f}%)"
        if cov["chunks_pct"] is not None
        else "chunks=unknown"
    )
    lines = [
        f"catalog:  {payload['path']}",
        (
            f"day:      {payload['month_day']}  frames={payload['total']}  "
            f"finished={counts['finished']} in_session={counts['in_session']} "
            f"needs_date_fix={counts['needs_date_fix']} backlog={counts['backlog']}"
        ),
        (
            f"coverage: {cov['catalog_files']} files  dated={cov['dated_pct']:.1f}%  "
            f"trusted_date={cov['trusted_date_pct']:.1f}%  {chunk_text}"
            + ("  (partial coverage)" if cov["partial"] else "")
        ),
    ]
    for year in payload["years"]:
        if year["frames"]:
            lines.append(f"  {year['year']}: {year['frame_count']} frames")
            for frame in year["frames"]:
                lines.append(
                    f"    [{frame['state_label']}] {frame['source']}:"
                    f"{frame['relative_path']}  {frame['dt'][:10]} "
                    f"({frame['date_label']})  preview={frame['preview']['label']}"
                )
        elif year["status"] == "no_frames":
            lines.append(
                f"  {year['year']}: no frames on {payload['month_day']} "
                f"({year['files_in_month']} files in month)"
            )
        else:
            lines.append(f"  {year['year']}: coverage gap ({year['status']})")
    return "\n".join(lines)
