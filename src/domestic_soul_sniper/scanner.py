"""Resumable metadata-only scanner that fills the photo catalog.

The scanner walks a local folder tree and records one ``files`` row per path:
path, size, mtime and extension only.  It never opens file contents, never
reads EXIF, and never writes to the scanned tree.

Progress commits per top-level subdirectory ("chunk").  Each chunk is tracked
in ``scan_chunks`` keyed by ``(source, chunk_path)``; a chunk that already
finished is skipped on the next run, so a scan that is interrupted or sleeps
resumes at the next uncompleted chunk.  Files are upserted on the natural key
``(source, relative_path)`` so a retried chunk never leaves duplicate rows.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import (
    classify_path,
    connect,
    default_catalog_path,
    init_catalog,
    utc_now_iso,
)

#: Chunk marker for files sitting directly in the scanned root.
ROOT_CHUNK = "."

#: Directory names pruned from the walk (Synology resource dirs and recycle).
EXCLUDED_DIR_NAMES = frozenset({"@eaDir", "#recycle"})

#: Junk file names skipped everywhere.
EXCLUDED_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})

#: Synology derivative files always end with one of these tokens.
EXCLUDED_SUFFIX_TOKENS = ("@synoresource", "@synoeastream")

CONFIDENCE_HIGH = 0.9
CONFIDENCE_MEDIUM = 0.4
CONFIDENCE_LOW = 0.1

#: Years that read as camera-clock epoch leftovers, not real captures.
EPOCH_LOOKING_YEARS = frozenset({1, 1969, 1970})

_FILENAME_DT_RE = re.compile(
    r"(?<!\d)(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"(?:[T_ ](?P<hour>\d{2})[-:_.](?P<minute>\d{2})[-:_.](?P<second>\d{2}))?"
    r"(?!\d)"
)
_FOLDER_MONTH_RE = re.compile(r"(?P<year>\d{4})-(?P<month>\d{1,2})")

_COUNT_KEYS = (
    "files_seen",
    "images",
    "videos",
    "stubs",
    "other_files",
    "dirs_seen",
    "total_bytes",
    "video_bytes",
    "stub_bytes",
)


class ScannerError(Exception):
    """A local scan could not be completed."""


@dataclass(frozen=True)
class FileRecord:
    """One metadata-only row for ``files``."""

    relative_path: str
    folder: str
    filename: str
    extension: str
    container: str
    frame_class: str
    is_stub: bool
    size_bytes: int
    mtime: float
    folder_year: int | None
    folder_month: int | None
    folder_year_month: str | None
    folder_dt: str | None
    folder_dt_raw: str | None
    filename_dt: str | None
    filename_dt_raw: str | None
    corrected_dt: str | None
    corrected_source: str | None
    confidence: float | None
    date_confidence_label: str | None


def is_excluded(relative_path: str | Path) -> bool:
    """True when the path is skipped by the scan exclusions.

    Covers ``@eaDir`` and ``#recycle`` directories, ``.DS_Store`` and
    ``Thumbs.db`` files, and Synology ``*.@synoresource`` /
    ``*.@synoeastream`` derivative files.
    """
    parts = Path(relative_path).parts
    if not parts:
        return False
    for part in parts[:-1]:
        if part in EXCLUDED_DIR_NAMES or part.startswith("@eaDir"):
            return True
    name = parts[-1]
    if name in EXCLUDED_FILE_NAMES:
        return True
    lowered = name.lower()
    return any(lowered.endswith(token) for token in EXCLUDED_SUFFIX_TOKENS)


def parse_filename_dt(name: str) -> tuple[str, str] | None:
    """Parse a filename timestamp into ``(iso, raw)``.

    Handles the ``2003-03-07T15-48-09-000-...`` dash-separated form (and the
    ``T``/space plus ``:``/``.`` variants).  Returns ``None`` when no valid
    calendar date is present.
    """
    match = _FILENAME_DT_RE.search(name)
    if match is None:
        return None
    try:
        dt = datetime(
            int(match["year"]),
            int(match["month"]),
            int(match["day"]),
            int(match["hour"] or 0),
            int(match["minute"] or 0),
            int(match["second"] or 0),
        )
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S"), match.group(0)


def parse_folder_dt(relative_path: str | Path) -> dict[str, Any]:
    """Derive folder year/month from the directory segments of a file path.

    Two folder shapes carry a month (GSD-336):

    * ``2004/2004-01`` - the month segment repeats the year (local scans).
    * ``2020/03`` - a bare month number straight after the year segment, as the
      NAS archive folders are named.

    Anything else (``2017/no-month``, ``1969/0001-12-iron_dragon``, root files
    under ``tommy``) keeps a NULL month on purpose.
    """
    return _parse_folder_parts(Path(relative_path).parts[:-1])


def parse_folder_name(folder: str | Path) -> dict[str, Any]:
    """Derive folder year/month from a folder path alone (no filename to strip).

    Same rules as ``parse_folder_dt``; used by the catalog backfill, which
    only has the stored ``folder`` column to work from.
    """
    return _parse_folder_parts(Path(folder).parts)


def _parse_folder_parts(dir_parts: tuple[str, ...]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "folder_year": None,
        "folder_month": None,
        "folder_year_month": None,
        "folder_dt": None,
        "folder_dt_raw": None,
    }
    year: int | None = None
    used: list[str] = []
    start = 0
    for index, part in enumerate(dir_parts):
        if len(part) == 4 and part.isdigit():
            year = int(part)
            used.append(part)
            start = index + 1
            break
    if year is None:
        return result
    result["folder_year"] = year

    month: int | None = None
    # ``2020/03``: the segment right after the year is a bare month number.
    # Only that position counts, so a later folder called "12" or "06" is not
    # mistaken for a month.
    if start < len(dir_parts):
        bare = dir_parts[start]
        if bare.isdigit() and len(bare) <= 2 and 1 <= int(bare) <= 12:
            month = int(bare)
            used.append(bare)
    if month is None:
        for part in dir_parts[start:]:
            match = _FOLDER_MONTH_RE.fullmatch(part)
            if match is None or int(match["year"]) != year:
                continue
            month = int(match["month"])
            if not 1 <= month <= 12:
                month = None
                continue
            used.append(part)
            break
    result["folder_dt_raw"] = "/".join(used)
    if month is not None:
        result["folder_month"] = month
        result["folder_year_month"] = f"{year:04d}-{month:02d}"
        result["folder_dt"] = f"{year:04d}-{month:02d}-01"
    return result


def _confidence_for_year(year: int, high: float) -> tuple[float, str]:
    if year in EPOCH_LOOKING_YEARS or year < 1900:
        return CONFIDENCE_LOW, "low"
    return high, "high" if high == CONFIDENCE_HIGH else "medium"


def build_file_record(relative_path: str, size_bytes: int, mtime: float) -> FileRecord:
    """Build the catalog row for one file from its path and stat only."""
    path = Path(relative_path)
    frame_class, container, is_stub = classify_path(path)
    folder = parse_folder_dt(relative_path)

    filename_dt: str | None = None
    filename_dt_raw: str | None = None
    corrected_dt: str | None = None
    corrected_source: str | None = None
    confidence: float | None = None
    label: str | None = None

    parsed = parse_filename_dt(path.name)
    if parsed is not None:
        filename_dt, filename_dt_raw = parsed
        confidence, label = _confidence_for_year(int(filename_dt[:4]), CONFIDENCE_HIGH)
        corrected_dt = filename_dt
        corrected_source = "filename"
    elif folder["folder_dt"] is not None:
        confidence, label = _confidence_for_year(int(folder["folder_year"]), CONFIDENCE_MEDIUM)
        corrected_dt = f"{folder['folder_dt']}T00:00:00"
        corrected_source = "folder"

    return FileRecord(
        relative_path=path.as_posix(),
        folder=path.parent.as_posix(),
        filename=path.name,
        extension=path.suffix.lower().lstrip("."),
        container=container,
        frame_class=frame_class,
        is_stub=is_stub,
        size_bytes=size_bytes,
        mtime=mtime,
        folder_year=folder["folder_year"],
        folder_month=folder["folder_month"],
        folder_year_month=folder["folder_year_month"],
        folder_dt=folder["folder_dt"],
        folder_dt_raw=folder["folder_dt_raw"],
        filename_dt=filename_dt,
        filename_dt_raw=filename_dt_raw,
        corrected_dt=corrected_dt,
        corrected_source=corrected_source,
        confidence=confidence,
        date_confidence_label=label,
    )


def empty_counts() -> dict[str, int]:
    return {key: 0 for key in _COUNT_KEYS}


def _accumulate(counts: dict[str, int], record: FileRecord) -> None:
    counts["files_seen"] += 1
    if record.is_stub:
        counts["stubs"] += 1
        counts["stub_bytes"] += record.size_bytes
    elif record.frame_class == "video":
        counts["videos"] += 1
        counts["video_bytes"] += record.size_bytes
    elif record.frame_class == "other":
        counts["other_files"] += 1
    else:
        counts["images"] += 1
        counts["total_bytes"] += record.size_bytes


def _walk_chunk(
    root: Path, chunk_path: str, counters: dict[str, int]
) -> Iterator[tuple[str, os.stat_result]]:
    """Yield ``(relative_path, stat)`` for every file in one chunk.

    Directories are walked with ``os.scandir``; symlinks are never followed
    and excluded directories are pruned before descending.
    """
    base = root if chunk_path == ROOT_CHUNK else root / chunk_path
    if chunk_path == ROOT_CHUNK:
        # Root-level chunk: files sitting directly in the scanned root only.
        counters["dirs_seen"] += 1
        with os.scandir(root) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        for entry in ordered:
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                continue
            if is_excluded(entry.name):
                continue
            yield entry.name, entry.stat(follow_symlinks=False)
        return
    stack = [base]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        counters["dirs_seen"] += 1
        for entry in ordered:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in EXCLUDED_DIR_NAMES or entry.name.startswith("@eaDir"):
                    continue
                stack.append(Path(entry.path))
                continue
            relative = Path(entry.path).relative_to(root).as_posix()
            if is_excluded(relative):
                continue
            yield relative, entry.stat(follow_symlinks=False)


def discover_chunks(root: Path) -> list[str]:
    """Top-level subdirectories of ``root``, plus ``.`` for root-level files."""
    with os.scandir(root) as entries:
        ordered = sorted(entries, key=lambda entry: entry.name)
    chunks: list[str] = []
    has_root_files = False
    for entry in ordered:
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            if entry.name in EXCLUDED_DIR_NAMES or entry.name.startswith("@eaDir"):
                continue
            chunks.append(entry.name)
        elif not is_excluded(entry.name):
            has_root_files = True
    if has_root_files:
        chunks.append(ROOT_CHUNK)
    return chunks


def _upsert_file(
    conn: sqlite3.Connection, source: str, record: FileRecord, run_id: int
) -> None:
    conn.execute(
        """
        INSERT INTO files (
            source, relative_path, folder, filename, extension, container,
            frame_class, is_stub, size_bytes, mtime,
            folder_year, folder_month, folder_year_month, folder_dt, folder_dt_raw,
            filename_dt, filename_dt_raw, corrected_dt, corrected_source,
            confidence, date_confidence_label, last_scan_run_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, relative_path) DO UPDATE SET
            folder = excluded.folder,
            filename = excluded.filename,
            extension = excluded.extension,
            container = excluded.container,
            frame_class = excluded.frame_class,
            is_stub = excluded.is_stub,
            size_bytes = excluded.size_bytes,
            mtime = excluded.mtime,
            folder_year = excluded.folder_year,
            folder_month = excluded.folder_month,
            folder_year_month = excluded.folder_year_month,
            folder_dt = excluded.folder_dt,
            folder_dt_raw = excluded.folder_dt_raw,
            filename_dt = excluded.filename_dt,
            filename_dt_raw = excluded.filename_dt_raw,
            corrected_source = CASE
                WHEN files.corrected_source IN ('user-uniform', 'user-frame')
                    THEN files.corrected_source
                ELSE excluded.corrected_source END,
            corrected_dt = CASE
                WHEN files.corrected_source IN ('user-uniform', 'user-frame')
                    THEN files.corrected_dt
                ELSE excluded.corrected_dt END,
            confidence = CASE
                WHEN files.corrected_source IN ('user-uniform', 'user-frame')
                    THEN files.confidence
                ELSE excluded.confidence END,
            date_confidence_label = CASE
                WHEN files.corrected_source IN ('user-uniform', 'user-frame')
                    THEN files.date_confidence_label
                ELSE excluded.date_confidence_label END,
            last_scan_run_id = excluded.last_scan_run_id,
            updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        """,
        (
            source,
            record.relative_path,
            record.folder,
            record.filename,
            record.extension,
            record.container,
            record.frame_class,
            1 if record.is_stub else 0,
            record.size_bytes,
            record.mtime,
            record.folder_year,
            record.folder_month,
            record.folder_year_month,
            record.folder_dt,
            record.folder_dt_raw,
            record.filename_dt,
            record.filename_dt_raw,
            record.corrected_dt,
            record.corrected_source,
            record.confidence,
            record.date_confidence_label,
            run_id,
        ),
    )


def _chunk_counts_update(conn: sqlite3.Connection, source: str, chunk: str, counts: dict[str, int]) -> None:
    conn.execute(
        """
        UPDATE scan_chunks SET
            status = 'completed',
            finished_at = ?,
            files_seen = ?, images = ?, videos = ?, stubs = ?, other_files = ?,
            dirs_seen = ?, total_bytes = ?, video_bytes = ?, stub_bytes = ?,
            error = NULL
        WHERE source = ? AND chunk_path = ?
        """,
        (
            utc_now_iso(),
            counts["files_seen"],
            counts["images"],
            counts["videos"],
            counts["stubs"],
            counts["other_files"],
            counts["dirs_seen"],
            counts["total_bytes"],
            counts["video_bytes"],
            counts["stub_bytes"],
            source,
            chunk,
        ),
    )


def _chunk_result(chunk_path: str, status: str, counts: dict[str, int]) -> dict[str, Any]:
    return {
        "chunk_path": chunk_path,
        "status": status,
        "files_seen": counts["files_seen"],
        "images": counts["images"],
        "videos": counts["videos"],
        "stubs": counts["stubs"],
        "other_files": counts["other_files"],
        "total_bytes": counts["total_bytes"],
        "video_bytes": counts["video_bytes"],
        "stub_bytes": counts["stub_bytes"],
    }


def open_scan_run(conn: sqlite3.Connection, source: str, root_path: str) -> int:
    """Close out any ghost running scan and insert a new ``running`` run."""
    started_at = utc_now_iso()
    # A run left 'running' by a killed process can be resumed by this one;
    # close it out so status/last_scan never reports a ghost active scan.
    conn.execute(
        "UPDATE scan_runs SET status = 'cancelled', finished_at = ?, "
        "error = 'interrupted before finish' WHERE source = ? AND status = 'running'",
        (started_at, source),
    )
    cursor = conn.execute(
        "INSERT INTO scan_runs (source, root_path, started_at, status) VALUES (?, ?, ?, 'running')",
        (source, root_path, started_at),
    )
    if cursor.lastrowid is None:
        raise ScannerError("scan run insert returned no id")
    run_id = int(cursor.lastrowid)
    conn.commit()
    return run_id


def begin_chunk(
    conn: sqlite3.Connection, *, source: str, chunk: str, root_path: str, run_id: int
) -> None:
    """Mark one chunk ``running``, resetting its counters."""
    conn.execute(
        """
        INSERT INTO scan_chunks (
            source, chunk_path, root_path, status, scan_run_id, started_at
        ) VALUES (?, ?, ?, 'running', ?, ?)
        ON CONFLICT (source, chunk_path) DO UPDATE SET
            root_path = excluded.root_path,
            status = 'running',
            scan_run_id = excluded.scan_run_id,
            started_at = excluded.started_at,
            finished_at = NULL,
            error = NULL,
            files_seen = 0, images = 0, videos = 0, stubs = 0,
            other_files = 0, dirs_seen = 0, total_bytes = 0,
            video_bytes = 0, stub_bytes = 0
        """,
        (source, chunk, root_path, run_id, utc_now_iso()),
    )
    conn.commit()


def import_file_row(
    conn: sqlite3.Connection,
    *,
    source: str,
    relative_path: str,
    size_bytes: int,
    mtime: float,
    run_id: int,
    counters: dict[str, int],
) -> None:
    """Build the row for one path from path/size/mtime only and upsert it."""
    record = build_file_record(relative_path, int(size_bytes), float(mtime))
    _upsert_file(conn, source, record, run_id)
    _accumulate(counters, record)


def complete_chunk(
    conn: sqlite3.Connection, *, source: str, chunk: str, counters: dict[str, int]
) -> None:
    """Mark one chunk ``completed`` with its counters and commit."""
    _chunk_counts_update(conn, source, chunk, counters)
    conn.commit()


def abort_chunk(
    conn: sqlite3.Connection,
    *,
    source: str,
    chunk: str,
    run_id: int,
    error: str,
) -> None:
    """Mark one chunk ``failed`` (keeping any rows already imported) and the run failed."""
    failed_at = utc_now_iso()
    conn.execute(
        "UPDATE scan_chunks SET status = 'failed', finished_at = ?, error = ? "
        "WHERE source = ? AND chunk_path = ?",
        (failed_at, error, source, chunk),
    )
    conn.execute(
        "UPDATE scan_runs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
        (failed_at, f"chunk {chunk}: {error}", run_id),
    )
    conn.commit()


def close_scan_run(conn: sqlite3.Connection, run_id: int, totals: dict[str, int]) -> None:
    """Mark the run ``completed`` with its accumulated totals and commit."""
    conn.execute(
        """
        UPDATE scan_runs SET
            finished_at = ?, status = 'completed',
            files_seen = ?, images = ?, videos = ?, stubs = ?, other_files = ?,
            dirs_seen = ?, total_bytes = ?, video_bytes = ?, stub_bytes = ?
        WHERE id = ?
        """,
        (
            utc_now_iso(),
            totals["files_seen"],
            totals["images"],
            totals["videos"],
            totals["stubs"],
            totals["other_files"],
            totals["dirs_seen"],
            totals["total_bytes"],
            totals["video_bytes"],
            totals["stub_bytes"],
            run_id,
        ),
    )
    conn.commit()


def _scan_chunk(
    conn: sqlite3.Connection,
    *,
    source: str,
    root: Path,
    chunk_path: str,
    run_id: int,
) -> dict[str, int]:
    counters = empty_counts()
    try:
        for relative, stat in _walk_chunk(root, chunk_path, counters):
            import_file_row(
                conn,
                source=source,
                relative_path=relative,
                size_bytes=int(stat.st_size),
                mtime=float(stat.st_mtime),
                run_id=run_id,
                counters=counters,
            )
        complete_chunk(conn, source=source, chunk=chunk_path, counters=counters)
    except Exception as exc:
        conn.rollback()
        failed_at = utc_now_iso()
        conn.execute(
            "UPDATE scan_chunks SET status = 'failed', finished_at = ?, error = ? "
            "WHERE source = ? AND chunk_path = ?",
            (failed_at, f"{type(exc).__name__}: {exc}", source, chunk_path),
        )
        conn.execute(
            "UPDATE scan_runs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
            (failed_at, f"chunk {chunk_path}: {type(exc).__name__}: {exc}", run_id),
        )
        conn.commit()
        raise ScannerError(f"chunk {chunk_path} failed: {type(exc).__name__}: {exc}") from exc
    return counters


def scan_local(
    root: str | Path,
    db_path: str | Path | None = None,
    *,
    source: str | None = None,
) -> dict[str, Any]:
    """Scan ``root`` (metadata only) into the catalog and return a summary.

    Completed chunks are skipped on re-run; unfinished or failed chunks are
    retried and their rows upserted, so no duplicate rows appear.
    """
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise ScannerError(f"not a directory: {root_path}")
    db_file = (
        Path(db_path).expanduser() if db_path is not None else default_catalog_path()
    )
    init_catalog(db_file)
    source_name = source or root_path.name

    chunks = discover_chunks(root_path)
    conn = connect(db_file)
    try:
        completed = {
            row["chunk_path"]
            for row in conn.execute(
                "SELECT chunk_path FROM scan_chunks WHERE source = ? AND status = 'completed'",
                (source_name,),
            )
        }

        results: list[dict[str, Any]] = []
        skipped = 0
        pending: list[str] = []
        for chunk in chunks:
            if chunk in completed:
                skipped += 1
                results.append(_chunk_result(chunk, "skipped", empty_counts()))
            else:
                pending.append(chunk)

        if not pending:
            return {
                "source": source_name,
                "root": str(root_path),
                "db": str(db_file),
                "scan_run_id": None,
                "status": "up_to_date",
                "chunks": results,
                "chunks_completed": 0,
                "chunks_skipped": skipped,
                "totals": empty_counts(),
            }

        run_id = open_scan_run(conn, source_name, str(root_path))

        totals = empty_counts()
        completed_now = 0
        for chunk in pending:
            begin_chunk(
                conn, source=source_name, chunk=chunk, root_path=str(root_path), run_id=run_id
            )

            counts = _scan_chunk(
                conn, source=source_name, root=root_path, chunk_path=chunk, run_id=run_id
            )
            for key in _COUNT_KEYS:
                totals[key] += counts[key]
            completed_now += 1
            results.append(_chunk_result(chunk, "completed", counts))

        close_scan_run(conn, run_id, totals)

        return {
            "source": source_name,
            "root": str(root_path),
            "db": str(db_file),
            "scan_run_id": run_id,
            "status": "completed",
            "chunks": results,
            "chunks_completed": completed_now,
            "chunks_skipped": skipped,
            "totals": totals,
        }
    finally:
        conn.close()


def format_scan_human(result: dict[str, Any]) -> str:
    lines = [
        f"catalog:  {result['db']}",
        (
            f"scan:     {result['source']} {result['status']} "
            f"run={result['scan_run_id']} "
            f"(completed={result['chunks_completed']} skipped={result['chunks_skipped']})"
        ),
    ]
    for chunk in result["chunks"]:
        if chunk["status"] == "skipped":
            lines.append(f"  chunk {chunk['chunk_path']}: skipped (already complete)")
            continue
        lines.append(
            f"  chunk {chunk['chunk_path']}: files={chunk['files_seen']} "
            f"images={chunk['images']} videos={chunk['videos']} "
            f"stubs={chunk['stubs']} other={chunk['other_files']} "
            f"bytes={chunk['total_bytes']}"
        )
    totals = result["totals"]
    lines.append(
        f"  total: files={totals['files_seen']} images={totals['images']} "
        f"videos={totals['videos']} stubs={totals['stubs']} "
        f"other={totals['other_files']} bytes={totals['total_bytes']}"
    )
    return "\n".join(lines)
