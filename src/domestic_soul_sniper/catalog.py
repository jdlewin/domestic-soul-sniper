"""Cross-library SQLite catalog for the photo backlog.

Invariant: ``session.yaml`` is the source of truth inside a session; the
catalog is a *regenerable* cross-library index built from files on disk and
their metadata.  Deleting the catalog must never lose information that is not
recoverable from the originals or ``session.yaml`` again.

Schema version is tracked in ``PRAGMA user_version``.  ``source`` names the
logical share/root (e.g. ``Family Photos``) and ``relative_path`` is relative
to that share root, so ``(source, relative_path)`` is the natural key.

Synology ``@eaDir`` resource stubs are recorded with ``is_stub=1`` and
``frame_class='stub'`` and are counted separately from real images in
``scan_runs`` and in status/stats totals.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .dates import (
    SQL_RESOLVED_DT,
    SQL_RESOLVED_SOURCE,
    USER_SOURCES,
    confidence_label,
    date_source_label,
    is_trusted_date,
    normalize_dt,
    parse_dt,
    resolve_date,
    resolve_dt,
)
from .paths import DEFAULT_CATALOG

SCHEMA_VERSION = 8

CATALOG_TABLES = ("files", "scan_runs")

#: SQL clause every "how much is in the library" query carries: a row whose
#: file was deleted on the NAS by an approved reclaim manifest (GSD-345) keeps
#: its place in ``files`` as a tombstone (``gone_at`` / ``gone_reason``) but is
#: no longer part of any total, listing or duplicate group.
LIVE_FILES = "gone_at IS NULL"

#: ``shards._ensure_shard_run`` records bookkeeping ``scan_runs`` rows whose
#: ``root_path`` is a ``shard:<source>:<chunk>:<run>`` marker, not a real
#: folder.  Those rows must never answer a source-root lookup (they sort as
#: the newest scan and would poison thumbnail/pull/dupes path building), so
#: every resolver filters them with this predicate.
SHARD_ROOT_PREFIX = "shard:"
_REAL_ROOT_SQL = "root_path IS NOT NULL AND root_path <> '' AND root_path NOT LIKE 'shard:%'"


def is_shard_marker(root_path: object) -> bool:
    """True for the synthetic ``shard:...`` scan-run markers (not a folder)."""
    return str(root_path or "").startswith(SHARD_ROOT_PREFIX)


def real_root_sql() -> str:
    """SQL predicate selecting only real (folder) roots from ``scan_runs``."""
    return _REAL_ROOT_SQL

#: Durable cull marks stored on the catalog row (GSD-320).  ``keep`` and
#: ``reject`` are marks; ``None`` (or ``''``) means unmarked/cleared.
CULL_STATES = ("keep", "reject")
CULL_CLEAR_WORDS = ("", "clear", "unmarked", "none", "null")

#: Machine sharpness hints (GSD-88).  A score is the variance of a Laplacian
#: edge filter on a grayscale copy scaled to a fixed size.  It is a suggestion
#: only: it never changes a cull mark.  Rows below the soft threshold get a
#: "looks soft" badge in the library view.  The default is a starting guess and
#: belongs to JD to tune.
SHARPNESS_SOFT_THRESHOLD = 100.0
LIBRARY_SORTS = ("date", "softest", "sharpest", "size")

RAW_EXTENSIONS = frozenset(
    {
        "raf",
        "cr2",
        "cr3",
        "nef",
        "arw",
        "dng",
        "orf",
        "rw2",
        "pef",
        "srw",
        "x3f",
        "3fr",
        "iiq",
    }
)
IMAGE_EXTENSIONS = frozenset(
    {
        "jpg",
        "jpeg",
        "tif",
        "tiff",
        "png",
        "heic",
        "heif",
        "webp",
        "bmp",
        "gif",
        "psd",
        "avif",
    }
)
VIDEO_EXTENSIONS = frozenset(
    {"mov", "mp4", "m4v", "avi", "mkv", "mts", "m2ts", "3gp", "wmv", "mpg", "mpeg"}
)


class CatalogError(Exception):
    """Base error for catalog operations."""


class CatalogSchemaError(CatalogError):
    """The database file has an incompatible or unknown catalog schema."""


_MIGRATION_V1 = """
CREATE TABLE scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    root_path TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
    files_seen INTEGER NOT NULL DEFAULT 0,
    images INTEGER NOT NULL DEFAULT 0,
    videos INTEGER NOT NULL DEFAULT 0,
    stubs INTEGER NOT NULL DEFAULT 0,
    other_files INTEGER NOT NULL DEFAULT 0,
    dirs_seen INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    video_bytes INTEGER NOT NULL DEFAULT 0,
    stub_bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    folder TEXT,
    filename TEXT,
    extension TEXT,
    container TEXT,
    frame_class TEXT NOT NULL DEFAULT 'other'
        CHECK (frame_class IN ('raw', 'jpeg', 'tiff', 'png', 'heic', 'image', 'video', 'stub', 'other')),
    is_stub INTEGER NOT NULL DEFAULT 0 CHECK (is_stub IN (0, 1)),
    size_bytes INTEGER,
    mtime REAL,
    folder_year INTEGER,
    folder_month INTEGER,
    folder_year_month TEXT,
    folder_dt TEXT,
    folder_dt_raw TEXT,
    filename_dt TEXT,
    filename_dt_raw TEXT,
    exif_dt TEXT,
    exif_dt_raw TEXT,
    corrected_dt TEXT,
    corrected_source TEXT
        CHECK (corrected_source IS NULL
               OR corrected_source IN ('filename', 'folder', 'exif', 'manual')),
    confidence REAL,
    sha256 TEXT,
    hashed_at TEXT,
    session_ref TEXT,
    last_scan_run_id INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (source, relative_path)
);

CREATE INDEX idx_files_size ON files (size_bytes);
CREATE INDEX idx_files_folder_year_month ON files (folder_year_month);
CREATE INDEX idx_files_corrected_month_day ON files (substr(corrected_dt, 6, 5));
CREATE INDEX idx_files_sha256 ON files (sha256) WHERE sha256 IS NOT NULL;
CREATE INDEX idx_files_session_ref ON files (session_ref) WHERE session_ref IS NOT NULL;
CREATE INDEX idx_files_source_folder ON files (source, folder_year_month);
CREATE INDEX idx_scan_runs_source_started ON scan_runs (source, started_at);
"""

_MIGRATION_V2 = """
CREATE TABLE scan_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    chunk_path TEXT NOT NULL,
    root_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'completed', 'failed')),
    scan_run_id INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
    started_at TEXT,
    finished_at TEXT,
    files_seen INTEGER NOT NULL DEFAULT 0,
    images INTEGER NOT NULL DEFAULT 0,
    videos INTEGER NOT NULL DEFAULT 0,
    stubs INTEGER NOT NULL DEFAULT 0,
    other_files INTEGER NOT NULL DEFAULT 0,
    dirs_seen INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    video_bytes INTEGER NOT NULL DEFAULT 0,
    stub_bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    UNIQUE (source, chunk_path)
);

CREATE INDEX idx_scan_chunks_source_status ON scan_chunks (source, status);
CREATE INDEX idx_scan_chunks_scan_run ON scan_chunks (scan_run_id);

ALTER TABLE files ADD COLUMN date_confidence_label TEXT
    CHECK (date_confidence_label IS NULL
           OR date_confidence_label IN ('high', 'medium', 'low'));
"""

#: v3 rebuilds ``files`` to widen ``corrected_source`` from the legacy
#: filename/folder/exif/manual set to the five correction labels.  SQLite
#: cannot alter a CHECK constraint in place, so copy-then-rename is required.
#: Legacy ``manual`` rows become ``user-frame``.
_MIGRATION_V3 = """
CREATE TABLE files_v3 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    folder TEXT,
    filename TEXT,
    extension TEXT,
    container TEXT,
    frame_class TEXT NOT NULL DEFAULT 'other'
        CHECK (frame_class IN ('raw', 'jpeg', 'tiff', 'png', 'heic', 'image', 'video', 'stub', 'other')),
    is_stub INTEGER NOT NULL DEFAULT 0 CHECK (is_stub IN (0, 1)),
    size_bytes INTEGER,
    mtime REAL,
    folder_year INTEGER,
    folder_month INTEGER,
    folder_year_month TEXT,
    folder_dt TEXT,
    folder_dt_raw TEXT,
    filename_dt TEXT,
    filename_dt_raw TEXT,
    exif_dt TEXT,
    exif_dt_raw TEXT,
    corrected_dt TEXT,
    corrected_source TEXT
        CHECK (corrected_source IS NULL
               OR corrected_source IN ('user-uniform', 'user-frame', 'exif', 'filename', 'folder')),
    confidence REAL,
    sha256 TEXT,
    hashed_at TEXT,
    session_ref TEXT,
    last_scan_run_id INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    date_confidence_label TEXT
        CHECK (date_confidence_label IS NULL
               OR date_confidence_label IN ('high', 'medium', 'low')),
    UNIQUE (source, relative_path)
);

INSERT INTO files_v3 (
    id, source, relative_path, folder, filename, extension, container,
    frame_class, is_stub, size_bytes, mtime,
    folder_year, folder_month, folder_year_month, folder_dt, folder_dt_raw,
    filename_dt, filename_dt_raw, exif_dt, exif_dt_raw,
    corrected_dt, corrected_source, confidence,
    sha256, hashed_at, session_ref, last_scan_run_id,
    created_at, updated_at, date_confidence_label
)
SELECT
    id, source, relative_path, folder, filename, extension, container,
    frame_class, is_stub, size_bytes, mtime,
    folder_year, folder_month, folder_year_month, folder_dt, folder_dt_raw,
    filename_dt, filename_dt_raw, exif_dt, exif_dt_raw,
    corrected_dt,
    CASE WHEN corrected_source = 'manual' THEN 'user-frame' ELSE corrected_source END,
    confidence,
    sha256, hashed_at, session_ref, last_scan_run_id,
    created_at, updated_at, date_confidence_label
FROM files;

DROP TABLE files;
ALTER TABLE files_v3 RENAME TO files;

CREATE INDEX idx_files_size ON files (size_bytes);
CREATE INDEX idx_files_folder_year_month ON files (folder_year_month);
CREATE INDEX idx_files_corrected_month_day ON files (substr(corrected_dt, 6, 5));
CREATE INDEX idx_files_sha256 ON files (sha256) WHERE sha256 IS NOT NULL;
CREATE INDEX idx_files_session_ref ON files (session_ref) WHERE session_ref IS NOT NULL;
CREATE INDEX idx_files_source_folder ON files (source, folder_year_month);
"""

#: v4 adds durable cull marks to every row (GSD-320).  A mark is a plain
#: database update on one row: ``cull_state`` holds keep/reject/NULL,
#: ``cull_marked_at`` is the ISO time of the last change (a clear updates it
#: too, so an older mark from another machine cannot come back on merge), and
#: ``cull_mark_source`` names where the mark was made (library, onthisday, a
#: session name).  Rescans and date fixes never touch these three columns.
_MIGRATION_V4 = """
ALTER TABLE files ADD COLUMN cull_state TEXT
    CHECK (cull_state IS NULL OR cull_state IN ('keep', 'reject'));
ALTER TABLE files ADD COLUMN cull_marked_at TEXT;
ALTER TABLE files ADD COLUMN cull_mark_source TEXT;

CREATE INDEX idx_files_folder_month_cull_state ON files (folder_year_month, cull_state);
"""

#: v5 stores the machine sharpness hint on every row (GSD-88).  It is a
#: suggestion score only; cull marks stay untouched.  A rescan keeps the score
#: because the file key (source, relative_path, size) is unchanged.
_MIGRATION_V5 = """
ALTER TABLE files ADD COLUMN sharpness REAL;
ALTER TABLE files ADD COLUMN sharpness_at TEXT;
ALTER TABLE files ADD COLUMN sharpness_backend TEXT;

CREATE INDEX idx_files_sharpness ON files (sharpness) WHERE sharpness IS NOT NULL;
"""

#: v6 has no table change: it fills ``folder_year`` / ``folder_month`` /
#: ``folder_year_month`` for rows whose folder path already says the month but
#: whose columns were left NULL (GSD-336).  The work is a Python pass
#: (``_backfill_folder_dates``) because it reuses the scanner's folder-date
#: rules instead of re-implementing them in SQL.
_MIGRATION_V6 = """
-- v6: folder date columns backfilled from the folder path (GSD-336).
SELECT 1;
"""

#: v7 adds the duplicate-marking columns (GSD-346): ``dupe_action`` is the
#: owner's per-copy verdict for identical files (sha256-confirmed), kept
#: separate from culling quality marks; ``dupe_marked_at`` is its merge
#: stamp, same newest-wins rule as cull marks.
_MIGRATION_V7 = """
-- v7: per-copy duplicate deletion marks (GSD-346).
ALTER TABLE files ADD COLUMN dupe_action TEXT
    CHECK (dupe_action IS NULL OR dupe_action IN ('keep', 'delete'));
ALTER TABLE files ADD COLUMN dupe_marked_at TEXT;
CREATE INDEX idx_files_sha256_size ON files (sha256, size_bytes)
    WHERE sha256 IS NOT NULL AND sha256 <> '';
CREATE INDEX idx_files_dupe_action ON files (dupe_action)
    WHERE dupe_action IS NOT NULL;
"""

#: v8 adds the reclaim tombstones (GSD-345).  ``gone_at`` is the ISO time the
#: file was deleted from the NAS by an approved reclaim manifest and
#: ``gone_reason`` names that manifest; a row with ``gone_at`` set stays in the
#: table as a record but leaves every total, listing and duplicate group.  The
#: tombstone is sticky in shard merges, so a replica cannot bring the row back.
_MIGRATION_V8 = """
-- v8: reclaim tombstones (GSD-345).
ALTER TABLE files ADD COLUMN gone_at TEXT;
ALTER TABLE files ADD COLUMN gone_reason TEXT;
CREATE INDEX idx_files_gone_at ON files (gone_at) WHERE gone_at IS NOT NULL;
"""

# Target schema version -> SQL script upgrading from the previous version.
MIGRATIONS: dict[int, str] = {
    1: _MIGRATION_V1,
    2: _MIGRATION_V2,
    3: _MIGRATION_V3,
    4: _MIGRATION_V4,
    5: _MIGRATION_V5,
    6: _MIGRATION_V6,
    7: _MIGRATION_V7,
    8: _MIGRATION_V8,
}


def default_catalog_path() -> Path:
    return Path(DEFAULT_CATALOG).expanduser()


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_ea_dir_stub(relative_path: str | Path) -> bool:
    """True when any path component is a Synology ``@eaDir`` resource dir."""
    parts = Path(relative_path).parts
    return any(part == "@eaDir" or part.startswith("@eaDir") for part in parts)


def container_for_extension(extension: str) -> str:
    ext = extension.lower().lstrip(".")
    if ext in ("jpg", "jpeg"):
        return "jpeg"
    if ext in ("tif", "tiff"):
        return "tiff"
    if ext in ("heic", "heif"):
        return "heic"
    if ext == "raf":
        return "raf"
    if ext in RAW_EXTENSIONS:
        return ext
    if ext:
        return ext
    return "unknown"


def classify_path(relative_path: str | Path) -> tuple[str, str, bool]:
    """Classify a share-relative path.

    Returns ``(frame_class, container, is_stub)``.  ``frame_class`` is one of
    ``raw``, ``jpeg``, ``tiff``, ``png``, ``heic``, ``image``, ``video``,
    ``stub`` or ``other``.  Real image frames never have ``is_stub`` set;
    ``@eaDir`` resource stubs are always ``stub`` even when their names end in
    ``.jpg``.  Videos are tracked separately from still images.
    """
    path = Path(relative_path)
    if is_ea_dir_stub(path):
        return "stub", "stub", True

    ext = path.suffix.lower().lstrip(".")
    container = container_for_extension(ext)
    if ext in VIDEO_EXTENSIONS:
        return "video", container, False
    if ext in RAW_EXTENSIONS:
        return "raw", container, False
    if ext in ("jpg", "jpeg"):
        return "jpeg", container, False
    if ext in ("tif", "tiff"):
        return "tiff", container, False
    if ext == "png":
        return "png", container, False
    if ext in ("heic", "heif"):
        return "heic", container, False
    if ext in ("webp", "bmp", "gif", "psd", "avif"):
        return "image", container, False
    return "other", container, False


def connect(path: str | Path = DEFAULT_CATALOG) -> sqlite3.Connection:
    conn = sqlite3.connect(str(Path(path).expanduser()))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row[0] for row in rows}


def _backfill_folder_dates(conn: sqlite3.Connection) -> int:
    """Fill folder year/month columns from the stored folder path (GSD-336).

    NAS-scanned rows were written with ``folder_year``, ``folder_month`` and
    ``folder_year_month`` NULL while the ``folder`` column held the right path
    (``2020/03``), so the library month filter found nothing.  This re-derives
    the three columns with the scanner's own rules (`parse_folder_name`) for
    every row that still has no folder month, in one transaction, and returns
    the number of rows written.

    Safe to run twice: rows already carrying a folder month are not selected,
    and rows whose folder has no dated month segment (``tommy`` root files,
    ``1969/0001-12-iron_dragon``) stay NULL.  ``folder_dt`` and ``folder_dt_raw``
    are left as scanned, so no resolved capture date changes here.
    """
    from .scanner import parse_folder_name

    rows = conn.execute(
        "SELECT id, folder FROM files"
        " WHERE folder_year_month IS NULL AND folder IS NOT NULL AND folder != ''"
    ).fetchall()
    updates: list[tuple[int | None, int | None, str, int]] = []
    for row in rows:
        parsed = parse_folder_name(row["folder"])
        if parsed["folder_year_month"] is None:
            continue
        updates.append(
            (
                parsed["folder_year"],
                parsed["folder_month"],
                parsed["folder_year_month"],
                int(row["id"]),
            )
        )
    if not updates:
        return 0
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN")
    try:
        conn.executemany(
            "UPDATE files SET folder_year = ?, folder_month = ?, folder_year_month = ?"
            " WHERE id = ? AND folder_year_month IS NULL",
            updates,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(updates)


#: Schema version -> Python step that runs right after its SQL script.
MIGRATION_STEPS: dict[int, Any] = {
    6: _backfill_folder_dates,
}


def init_catalog(path: str | Path | None = None) -> dict[str, Any]:
    """Create or migrate the catalog schema.  Idempotent."""
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = connect(db_path)
    try:
        version = _schema_version(conn)
        existing_tables = _table_names(conn)

        if version == 0 and existing_tables:
            raise CatalogSchemaError(
                f"{db_path} is an existing SQLite database that is not a catalog "
                f"(user_version=0, tables={sorted(existing_tables)})"
            )
        if version > SCHEMA_VERSION:
            raise CatalogSchemaError(
                f"{db_path} has schema version {version}, newer than supported "
                f"version {SCHEMA_VERSION}"
            )

        created = version == 0 and not existing_tables and SCHEMA_VERSION >= 1
        previous = version
        folder_dates_filled = 0

        if version == 0:
            conn.execute("PRAGMA journal_mode = WAL")
        for target in range(version + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS.get(target)
            if script is None:
                raise CatalogSchemaError(f"missing migration to schema version {target}")
            conn.executescript(script)
            step = MIGRATION_STEPS.get(target)
            if step is not None:
                folder_dates_filled += int(step(conn) or 0)
            conn.execute(f"PRAGMA user_version = {target}")
            conn.commit()

        return {
            "path": str(db_path),
            "schema_version": SCHEMA_VERSION,
            "created": bool(created),
            "previous_version": previous,
            "folder_dates_filled": folder_dates_filled,
        }
    finally:
        conn.close()


def _inspect(path: str | Path) -> tuple[Path, int | None, set[str]]:
    db_path = Path(path).expanduser()
    if not db_path.is_file():
        return db_path, None, set()
    conn = connect(db_path)
    try:
        tables = _table_names(conn)
        if not tables:
            return db_path, None, set()
        if not set(CATALOG_TABLES).issubset(tables) or _schema_version(conn) == 0:
            raise CatalogSchemaError(f"{db_path} is not a domestic-soul-sniper catalog")
        version = _schema_version(conn)
        if version > SCHEMA_VERSION:
            raise CatalogSchemaError(
                f"{db_path} has schema version {version}, newer than supported "
                f"version {SCHEMA_VERSION}"
            )
        if version < SCHEMA_VERSION:
            raise CatalogSchemaError(
                f"{db_path} is schema version {version}; this needs schema "
                f"version {SCHEMA_VERSION}. Run `photo catalog init` to migrate it first."
            )
        return db_path, version, tables
    finally:
        conn.close()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS files,
            COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
            COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
            COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
            COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'other' THEN 1 ELSE 0 END), 0) AS other,
            COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN size_bytes ELSE 0 END), 0) AS bytes,
            COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN size_bytes ELSE 0 END), 0) AS video_bytes,
            COALESCE(SUM(CASE WHEN sha256 IS NOT NULL THEN 1 ELSE 0 END), 0) AS hashed,
            COALESCE(SUM(CASE WHEN session_ref IS NOT NULL THEN 1 ELSE 0 END), 0) AS sessions
        FROM files
        WHERE {LIVE_FILES}
        """
    ).fetchone()
    scan_runs = conn.execute("SELECT COUNT(*) FROM scan_runs").fetchone()[0]
    return {
        "files": int(row["files"]),
        "images": int(row["images"]),
        "videos": int(row["videos"]),
        "stubs": int(row["stubs"]),
        "other": int(row["other"]),
        "bytes": int(row["bytes"]),
        "video_bytes": int(row["video_bytes"]),
        "hashed": int(row["hashed"]),
        "sessions": int(row["sessions"]),
        "scan_runs": int(scan_runs),
    }


def _empty_counts() -> dict[str, int]:
    return {
        "files": 0,
        "images": 0,
        "videos": 0,
        "stubs": 0,
        "other": 0,
        "bytes": 0,
        "video_bytes": 0,
        "hashed": 0,
        "sessions": 0,
        "scan_runs": 0,
    }


def _last_scan(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, source, root_path, started_at, finished_at, status,
               files_seen, images, videos, stubs, other_files, dirs_seen,
               total_bytes, video_bytes, stub_bytes, error
        FROM scan_runs
        ORDER BY started_at DESC, id DESC
        LIMIT 1
        """
    ).fetchone()
    return dict(row) if row else None


def catalog_status(path: str | Path | None = None) -> dict[str, Any]:
    """Report catalog presence, schema version, counts and last scan."""
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "db_size_bytes": db_path.stat().st_size if db_path.is_file() else 0,
            "counts": _empty_counts(),
            "last_scan": None,
        }

    conn = connect(db_path)
    try:
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "db_size_bytes": db_path.stat().st_size,
            "counts": _counts(conn),
            "last_scan": _last_scan(conn),
        }
    finally:
        conn.close()


def catalog_stats(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    """Aggregate totals, plus breakdowns by source and folder year."""
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "totals": _empty_counts(),
            "by_source": [],
            "by_year": [],
            "by_frame_class": [],
            "last_scan": None,
        }

    clauses: list[str] = [LIVE_FILES]
    params: list[Any] = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if year is not None:
        clauses.append("folder_year = ?")
        params.append(year)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn = connect(db_path)
    try:
        filtered = conn.execute(
            f"""
            SELECT
                COUNT(*) AS files,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'other' THEN 1 ELSE 0 END), 0) AS other,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN size_bytes ELSE 0 END), 0) AS bytes,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN size_bytes ELSE 0 END), 0) AS video_bytes,
                COALESCE(SUM(CASE WHEN sha256 IS NOT NULL THEN 1 ELSE 0 END), 0) AS hashed,
                COALESCE(SUM(CASE WHEN session_ref IS NOT NULL THEN 1 ELSE 0 END), 0) AS sessions
            FROM files {where}
            """,
            params,
        ).fetchone()
        # sqlite3.Row iteration yields values, not column names, so ``in row``
        # cannot be used here; keys() is the correct way to get column names.
        totals = {key: int(filtered[key]) for key in filtered.keys()}  # noqa: SIM118
        run_clauses = ["source = ?"] if source is not None else []
        run_params: list[Any] = [source] if source is not None else []
        scan_runs = conn.execute(
            f"SELECT COUNT(*) FROM scan_runs {'WHERE ' + ' AND '.join(run_clauses) if run_clauses else ''}",
            run_params,
        ).fetchone()[0]
        totals["scan_runs"] = int(scan_runs)

        by_source = [
            {
                "source": row["source"],
                "files": int(row["files"]),
                "images": int(row["images"]),
                "videos": int(row["videos"]),
                "stubs": int(row["stubs"]),
                "other": int(row["other"]),
                "bytes": int(row["bytes"]),
                "video_bytes": int(row["video_bytes"]),
            }
            for row in conn.execute(
                f"""
                SELECT source,
                    COUNT(*) AS files,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                    COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'other' THEN 1 ELSE 0 END), 0) AS other,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN size_bytes ELSE 0 END), 0) AS bytes,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN size_bytes ELSE 0 END), 0) AS video_bytes
                FROM files {where}
                GROUP BY source
                ORDER BY source
                """,
                params,
            )
        ]

        year_clauses = list(clauses)
        year_params = list(params)
        by_year = [
            {
                "folder_year": row["folder_year"],
                "files": int(row["files"]),
                "images": int(row["images"]),
                "videos": int(row["videos"]),
                "stubs": int(row["stubs"]),
                "bytes": int(row["bytes"]),
            }
            for row in conn.execute(
                f"""
                SELECT folder_year,
                    COUNT(*) AS files,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                    COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
                    COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN size_bytes ELSE 0 END), 0) AS bytes
                FROM files {f"WHERE {' AND '.join(year_clauses)}" if year_clauses else ''}
                GROUP BY folder_year
                ORDER BY folder_year
                """,
                year_params,
            )
        ]

        by_frame_class = [
            {
                "frame_class": row["frame_class"],
                "files": int(row["files"]),
                "bytes": int(row["bytes"]),
            }
            for row in conn.execute(
                f"""
                SELECT frame_class,
                    COUNT(*) AS files,
                    COALESCE(SUM(size_bytes), 0) AS bytes
                FROM files {where}
                GROUP BY frame_class
                ORDER BY frame_class
                """,
                params,
            )
        ]

        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "totals": totals,
            "by_source": by_source,
            "by_year": by_year,
            "by_frame_class": by_frame_class,
            "last_scan": _last_scan(conn),
        }
    finally:
        conn.close()


def folder_report(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    chunk: str | None = None,
) -> dict[str, Any]:
    """Totals and by-format breakdown for one source (optionally one chunk).

    ``chunk`` is a scan chunk path relative to the source root (``2021/2021-07``
    or ``.`` for files sitting directly in the root).  This is the payload for
    the per-folder Linear scoreboard comment, so a session can post facts
    without re-deriving them from the DB.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "source": source,
            "chunk": chunk,
            "totals": _empty_counts(),
            "by_format": [],
        }

    clauses: list[str] = [LIVE_FILES]
    params: list[Any] = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if chunk is not None:
        if chunk in ("", "."):
            clauses.append("instr(relative_path, '/') = 0")
        else:
            prefix = chunk.rstrip("/") + "/"
            clauses.append("substr(relative_path, 1, length(?)) = ?")
            params.extend([prefix, prefix])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn = connect(db_path)
    try:
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS files,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'other' THEN 1 ELSE 0 END), 0) AS other,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN size_bytes ELSE 0 END), 0) AS bytes,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'video' THEN size_bytes ELSE 0 END), 0) AS video_bytes,
                COALESCE(SUM(CASE WHEN is_stub = 1 THEN size_bytes ELSE 0 END), 0) AS stub_bytes,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class = 'other' THEN size_bytes ELSE 0 END), 0) AS other_bytes,
                COALESCE(SUM(size_bytes), 0) AS all_bytes
            FROM files {where}
            """,
            params,
        ).fetchone()
        totals: dict[str, Any] = {key: int(row[key]) for key in row.keys()}  # noqa: SIM118
        totals["gb"] = round(totals["all_bytes"] / 1_000_000_000, 3)
        totals["gib"] = round(totals["all_bytes"] / (1024**3), 3)

        by_format = [
            {
                "extension": row["extension"] or "(none)",
                "files": int(row["files"]),
                "real_files": int(row["real_files"]),
                "stubs": int(row["stubs"]),
                "bytes": int(row["bytes"]),
                "gb": round(int(row["bytes"]) / 1_000_000_000, 3),
            }
            for row in conn.execute(
                f"""
                SELECT extension,
                    COUNT(*) AS files,
                    COALESCE(SUM(CASE WHEN is_stub = 1 THEN 0 ELSE 1 END), 0) AS real_files,
                    COALESCE(SUM(CASE WHEN is_stub = 1 THEN 1 ELSE 0 END), 0) AS stubs,
                    COALESCE(SUM(size_bytes), 0) AS bytes
                FROM files {where}
                GROUP BY extension
                ORDER BY bytes DESC, files DESC, extension
                """,
                params,
            )
        ]

        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "chunk": chunk,
            "totals": totals,
            "by_format": by_format,
        }
    finally:
        conn.close()


def format_report_human(report: dict[str, Any]) -> str:
    if not report["initialized"]:
        return f"catalog:  {report['path']}\nreport:   not initialized (run `photo catalog init`)\n"
    totals = report["totals"]
    scope = report["source"] or "(all sources)"
    if report["chunk"] is not None:
        scope = f"{scope} :: {report['chunk']}"
    lines = [
        f"catalog:  {report['path']}",
        f"scope:    {scope}",
        (
            f"files:    {totals['files']} (images={totals['images']} "
            f"videos={totals['videos']} stubs={totals['stubs']} other={totals['other']}) "
            f"| {totals['gb']:.2f} GB ({totals['gib']:.2f} GiB)"
        ),
        (
            f"bytes:    {totals['all_bytes']} (images={totals['bytes']} "
            f"videos={totals['video_bytes']} stubs={totals['stub_bytes']} "
            f"other={totals['other_bytes']})"
        ),
    ]
    if report["by_format"]:
        lines.append("by format:")
        for entry in report["by_format"]:
            lines.append(
                f"  {entry['extension']}: files={entry['files']} "
                f"real={entry['real_files']} stubs={entry['stubs']} "
                f"bytes={entry['bytes']} gb={entry['gb']:.2f}"
            )
    return "\n".join(lines)


def format_status_human(status: dict[str, Any]) -> str:
    counts = status["counts"]
    lines = [
        f"catalog:  {status['path']}",
        (
            f"schema:   v{status['schema_version']} (initialized)"
            if status["initialized"]
            else "schema:   not initialized (run `photo catalog init`)"
        ),
        (
            f"files:    {counts['files']} "
            f"(images={counts['images']} videos={counts['videos']} "
            f"stubs={counts['stubs']} other={counts['other']})"
        ),
        f"bytes:    {counts['bytes']}",
        f"hashed:   {counts['hashed']}  sessions: {counts['sessions']}",
    ]
    last_scan = status.get("last_scan")
    if last_scan:
        lines.append(
            f"scans:    {counts['scan_runs']} (last: {last_scan['source']} "
            f"{last_scan['status']} at {last_scan['started_at']}, "
            f"images={last_scan['images']} stubs={last_scan['stubs']})"
        )
    else:
        lines.append(f"scans:    {counts['scan_runs']} (last: none)")
    return "\n".join(lines)


def format_stats_human(stats: dict[str, Any]) -> str:
    totals = stats["totals"]
    lines = [
        f"catalog:  {stats['path']}",
        (
            f"totals:   images={totals['images']} videos={totals['videos']} "
            f"stubs={totals['stubs']} other={totals['other']} "
            f"files={totals['files']} bytes={totals['bytes']}"
            if stats["initialized"]
            else "totals:   not initialized (run `photo catalog init`)"
        ),
    ]
    if stats["by_source"]:
        lines.append("by source:")
        for entry in stats["by_source"]:
            lines.append(
                f"  {entry['source']}: images={entry['images']} videos={entry['videos']} "
                f"stubs={entry['stubs']} other={entry['other']} bytes={entry['bytes']}"
            )
    if stats["by_year"]:
        lines.append("by year:")
        for entry in stats["by_year"]:
            lines.append(
                f"  {entry['folder_year']}: images={entry['images']} "
                f"videos={entry['videos']} stubs={entry['stubs']} bytes={entry['bytes']}"
            )
    if stats["by_frame_class"]:
        lines.append("by frame class:")
        for entry in stats["by_frame_class"]:
            lines.append(f"  {entry['frame_class']}: files={entry['files']} bytes={entry['bytes']}")
    return "\n".join(lines)


def _resolved_rows_cte(where: str, params: list[Any]) -> tuple[str, list[Any]]:
    """Sub-select exposing each file's best-available date as ``resolved_dt``."""
    live = f"{where} AND {LIVE_FILES}" if where.strip() else f"WHERE {LIVE_FILES}"
    sql = f"""
        SELECT id, source, relative_path, filename, folder, frame_class, is_stub,
               extension, size_bytes, folder_year_month, corrected_dt, corrected_source,
               exif_dt, filename_dt, folder_dt, confidence, session_ref,
               cull_state, cull_marked_at, cull_mark_source,
               sharpness, sharpness_at, sharpness_backend,
               sha256, dupe_action, dupe_marked_at,
               {SQL_RESOLVED_DT} AS resolved_dt,
               {SQL_RESOLVED_SOURCE} AS resolved_source
        FROM files {live}
    """
    return sql, params


def catalog_months_by_date(
    path: str | Path | None = None,
    *,
    source: str | None = None,
) -> dict[str, Any]:
    """Month aggregates bucketed by best-available (corrected when present) date."""
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "months": [],
            "undated": 0,
        }

    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        clauses = ["substr(resolved_dt, 1, 7) <> ''"]
        qparams = list(params)
        if source is not None:
            clauses.append("source = ?")
            qparams.append(source)
        where = "WHERE " + " AND ".join(clauses)
        months = [
            {
                "month": row["month"],
                "files": int(row["files"]),
                "images": int(row["images"]),
                "videos": int(row["videos"]),
                "bytes": int(row["bytes"]),
            }
            for row in conn.execute(
                f"""
                SELECT substr(resolved_dt, 1, 7) AS month,
                    COUNT(*) AS files,
                    COALESCE(SUM(CASE WHEN frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                    COALESCE(SUM(CASE WHEN frame_class = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                    COALESCE(SUM(COALESCE(size_bytes, 0)), 0) AS bytes
                FROM ({sub}) {where}
                GROUP BY month
                ORDER BY month
                """,
                qparams,
            )
        ]
        undated_clauses = ["resolved_dt IS NULL OR resolved_dt = ''"]
        uparams: list[Any] = []
        if source is not None:
            undated_clauses.append("source = ?")
            uparams.append(source)
        undated = int(
            conn.execute(
                f"SELECT COUNT(*) FROM ({sub}) WHERE {' AND '.join(undated_clauses)}",
                [*params, *uparams],
            ).fetchone()[0]
        )
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "months": months,
            "undated": undated,
        }
    finally:
        conn.close()


def catalog_day_counts(
    path: str | Path | None = None,
    *,
    source: str | None = None,
) -> dict[str, Any]:
    """Files per calendar month-day (MM-DD) across every year (GSD-329).

    Uses the same best-available resolved date as ``catalog_months_by_date``
    so the calendar dots and the On This Day summary take one fetch instead
    of 31 On This Day calls.  Each entry carries the file count and the
    earliest / latest capture year for that day.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "days": {},
            "earliest_year": None,
            "latest_year": None,
        }

    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        clauses = ["substr(resolved_dt, 6, 5) <> ''"]
        qparams = list(params)
        if source is not None:
            clauses.append("source = ?")
            qparams.append(source)
        where = "WHERE " + " AND ".join(clauses)
        days: dict[str, dict[str, int]] = {}
        for row in conn.execute(
            f"""
            SELECT substr(resolved_dt, 6, 5) AS month_day,
                COUNT(*) AS files,
                MIN(CAST(substr(resolved_dt, 1, 4) AS INTEGER)) AS first_year,
                MAX(CAST(substr(resolved_dt, 1, 4) AS INTEGER)) AS last_year
            FROM ({sub}) {where}
            GROUP BY month_day
            ORDER BY month_day
            """,
            qparams,
        ):
            days[str(row["month_day"])] = {
                "files": int(row["files"]),
                "first": int(row["first_year"]),
                "last": int(row["last_year"]),
            }
        years = [
            year
            for day in days.values()
            for year in (day["first"], day["last"])
        ]
        payload: dict[str, Any] = {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "days": days,
            "earliest_year": min(years) if years else None,
            "latest_year": max(years) if years else None,
        }
        # The plan called for a simple day -> counts map; keep the day keys
        # at the top level too so either shape works for callers.
        for month_day, counts in days.items():
            payload[month_day] = counts
        return payload
    finally:
        conn.close()


def catalog_source_roots(
    path: str | Path | None = None,
) -> dict[str, str]:
    """Latest scanned root path per source (from scan_chunks / scan_runs).

    Feeds the library chrome so sessionize panel can resolve a visible
    library folder to the absolute parent folder the sessionizer expects.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {}
    conn = connect(db_path)
    try:
        roots: dict[str, str] = {}
        rows = conn.execute(
            f"""
            SELECT source, root_path FROM scan_runs
            WHERE {_REAL_ROOT_SQL}
            ORDER BY id
            """
        ).fetchall()
        for row in rows:
            roots[str(row["source"])] = str(row["root_path"])
        chunk_rows = conn.execute(
            """
            SELECT source, root_path FROM scan_chunks
            WHERE root_path IS NOT NULL AND root_path <> ''
            ORDER BY id
            """
        ).fetchall()
        for row in chunk_rows:
            roots[str(row["source"])] = str(row["root_path"])
        return roots
    finally:
        conn.close()


def normalize_month_day(month_day: str) -> str:
    """Validate and zero-pad a calendar day given as ``MM-DD``."""
    import re as _re

    if not _re.fullmatch(r"\d{1,2}-\d{1,2}", (month_day or "").strip()):
        raise ValueError("on-this-day wants MM-DD, e.g. 08-13")
    probe = datetime.strptime(f"2000-{month_day.strip()}", "%Y-%m-%d")
    return f"{probe.month:02d}-{probe.day:02d}"


def catalog_on_this_day(
    path: str | Path | None = None,
    *,
    month_day: str,
    source: str | None = None,
) -> dict[str, Any]:
    """Group frames by year for one calendar day (MM-DD) using resolved dates."""
    month_day = normalize_month_day(month_day)

    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "month_day": month_day,
            "groups": [],
            "total": 0,
        }

    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        clauses = ["substr(resolved_dt, 6, 5) = ?"]
        params = [*params, month_day]
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        rows = conn.execute(
            f"""
            SELECT * FROM ({sub})
            WHERE {' AND '.join(clauses)}
            ORDER BY resolved_dt, source, relative_path
            """,
            params,
        ).fetchall()
        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            resolved = resolve_date(dict(row))
            if resolved.dt is None:
                continue
            day = resolved.dt[:10]
            group = groups.setdefault(
                day,
                {"date": day, "year": int(day[:4]), "files": 0, "frames": []},
            )
            group["files"] += 1
            trusted = is_trusted_date(resolved)
            group["frames"].append(
                {
                    "source": row["source"],
                    "relative_path": row["relative_path"],
                    "filename": row["filename"],
                    "frame_class": row["frame_class"],
                    "folder": row["folder"],
                    "size_bytes": int(row["size_bytes"] or 0),
                    "session_ref": row["session_ref"],
                    "dt": resolved.dt,
                    "date_source": resolved.source,
                    "date_label": date_source_label(resolved.source),
                    "date_trusted": trusted,
                    "date_fallback": not trusted,
                    "confidence": resolved.confidence,
                    "confidence_label": resolved.label,
                    "cull_state": row["cull_state"] or None,
                    "cull_marked_at": row["cull_marked_at"],
                    "cull_mark_source": row["cull_mark_source"],
                    "sharpness": row["sharpness"],
                    "sharpness_at": row["sharpness_at"],
                    "sharpness_backend": row["sharpness_backend"],
                }
            )
        ordered = [groups[key] for key in sorted(groups)]
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "month_day": month_day,
            "groups": ordered,
            "total": sum(group["files"] for group in ordered),
        }
    finally:
        conn.close()


def _strip_frame(row: dict[str, Any]) -> dict[str, Any]:
    resolved = resolve_date(row)
    return {
        "source": row["source"],
        "relative_path": row["relative_path"],
        "filename": row["filename"],
        "frame_class": row["frame_class"],
        "folder": row.get("folder"),
        "size_bytes": int(row.get("size_bytes") or 0),
        "dt": resolved.dt,
        "date_source": resolved.source,
        "confidence": resolved.confidence,
        "confidence_label": resolved.label,
        "user_corrected": resolved.source in USER_SOURCES,
        "cull_state": row.get("cull_state") or None,
        "cull_marked_at": row.get("cull_marked_at"),
        "cull_mark_source": row.get("cull_mark_source"),
        "sharpness": row.get("sharpness"),
        "sharpness_at": row.get("sharpness_at"),
        "sharpness_backend": row.get("sharpness_backend"),
    }


def neighbor_strip(
    path: str | Path | None = None,
    *,
    day: str | None = None,
    month: str | None = None,
    source: str | None = None,
    limit: int = 48,
) -> dict[str, Any]:
    """Frames for the day before, the selected day, and the day after.

    Dates are best-available dates (user correction first).  With only
    ``month`` given, the selected day is the busiest day in that month.
    """
    from datetime import date as _date
    from datetime import timedelta as _td

    if limit < 1:
        raise ValueError("limit must be >= 1")
    month_param: str | None = None
    if month is not None:
        try:
            parsed_month = datetime.strptime(month, "%Y-%m")
        except ValueError as e:
            raise ValueError("month wants YYYY-MM") from e
        month_param = f"{parsed_month.year:04d}-{parsed_month.month:02d}"
    selected: _date | None = None
    if day is not None:
        try:
            selected = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError as e:
            raise ValueError("day wants YYYY-MM-DD") from e
    elif month_param is None:
        raise ValueError("neighbor strip needs --day or --month")

    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "month": month_param,
            "selected_day": selected.isoformat() if selected else None,
            "days": [],
        }

    conn = connect(db_path)
    try:
        if selected is None:
            sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
            clauses = ["substr(resolved_dt, 1, 7) = ?"]
            qparams = [*params, month_param]
            if source is not None:
                clauses.append("source = ?")
                qparams.append(source)
            row = conn.execute(
                f"""
                SELECT substr(resolved_dt, 1, 10) AS day, COUNT(*) AS files
                FROM ({sub}) WHERE {' AND '.join(clauses)}
                GROUP BY day
                ORDER BY files DESC, day ASC
                LIMIT 1
                """,
                qparams,
            ).fetchone()
            if row is None:
                return {
                    "path": str(db_path),
                    "initialized": True,
                    "schema_version": version,
                    "source": source,
                    "month": month_param,
                    "selected_day": None,
                    "days": [],
                }
            selected = _date.fromisoformat(row["day"])

        roles = (
            ("previous", selected - _td(days=1)),
            ("selected", selected),
            ("next", selected + _td(days=1)),
        )
        days = []
        for role, target in roles:
            iso = target.isoformat()
            sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
            clauses = ["substr(resolved_dt, 1, 10) = ?"]
            qparams = [*params, iso]
            if source is not None:
                clauses.append("source = ?")
                qparams.append(source)
            where = "WHERE " + " AND ".join(clauses)
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM ({sub}) {where}", qparams
                ).fetchone()[0]
            )
            frame_rows = conn.execute(
                f"""
                SELECT * FROM ({sub}) {where}
                ORDER BY resolved_dt, source, relative_path
                LIMIT ?
                """,
                [*qparams, int(limit)],
            ).fetchall()
            days.append(
                {
                    "role": role,
                    "date": iso,
                    "count": total,
                    "truncated": total > len(frame_rows),
                    "frames": [_strip_frame(dict(r)) for r in frame_rows],
                }
            )
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "month": month_param,
            "selected_day": selected.isoformat(),
            "days": days,
        }
    finally:
        conn.close()


def _clean_catalog_relative(relative_path: str) -> str:
    rel = str(relative_path or "")
    if not rel or "\x00" in rel or "\\" in rel or len(rel) > 1024:
        raise ValueError("bad catalog path")
    parts = rel.split("/")
    if rel.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ValueError("bad catalog path")
    return rel


def normalize_cull_state(state: str) -> str | None:
    """Map a mark word to ``keep``, ``reject`` or ``None`` (clear)."""
    word = str(state or "").strip().lower()
    if word in CULL_CLEAR_WORDS:
        return None
    if word in CULL_STATES:
        return word
    raise ValueError("cull state wants keep, reject or clear")


def set_cull_mark(
    path: str | Path | None = None,
    *,
    source: str,
    relative_path: str,
    state: str,
    mark_source: str | None = None,
    marked_at: str | None = None,
) -> dict[str, Any]:
    """Store a keep/reject/clear mark on one catalog row (GSD-320).

    A clear sets ``cull_state`` to NULL but still stamps ``cull_marked_at``, so
    a newer clear beats an older mark when two machines merge.  The row must
    already exist in the catalog; the catalog is the only path authority.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    normalized = normalize_cull_state(state)
    rel = _clean_catalog_relative(relative_path)
    src = str(source or "").strip()
    if not src:
        raise ValueError("source is required")
    label = str(mark_source or "web").strip()[:64] or "web"
    stamp = marked_at or utc_now_iso()

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, sha256 FROM files WHERE source = ? AND relative_path = ?",
            (src, rel),
        ).fetchone()
        if row is None:
            raise ValueError("path is not a catalog row")
        conn.execute(
            "UPDATE files SET cull_state = ?, cull_marked_at = ?, cull_mark_source = ? "
            "WHERE id = ?",
            (normalized, stamp, label, row["id"]),
        )
        # A rejected photo is rejected everywhere: reject ripples to every
        # sha256-confirmed twin copy (GSD-346).  A clear does not ripple —
        # undoing one mark should not silently un-reject other files.
        rippled = 0
        if normalized == "reject" and row["sha256"]:
            twin = conn.execute(
                "UPDATE files SET cull_state = 'reject', cull_marked_at = ?, "
                "cull_mark_source = ? WHERE sha256 = ? AND is_stub = 0 "
                "AND NOT (source = ? AND relative_path = ?)",
                (stamp, label, row["sha256"], src, rel),
            )
            rippled = twin.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return {
        "source": src,
        "relative_path": rel,
        "cull_state": normalized,
        "cull_marked_at": stamp,
        "cull_mark_source": label,
        "rippled_twins": rippled,
    }


def set_sharpness(
    path: str | Path | None = None,
    *,
    source: str,
    relative_path: str,
    score: float,
    backend: str | None = None,
    scored_at: str | None = None,
) -> dict[str, Any]:
    """Store a machine sharpness hint on one catalog row (GSD-88).

    The score is a suggestion only: this never touches cull marks.  The row
    must already exist in the catalog; the catalog is the only path authority.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    rel = _clean_catalog_relative(relative_path)
    src = str(source or "").strip()
    if not src:
        raise ValueError("source is required")
    try:
        value = float(score)
    except (TypeError, ValueError) as exc:
        raise ValueError("sharpness score wants a number") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError("sharpness score wants a finite number >= 0")
    label = str(backend or "").strip()[:32] or None
    stamp = scored_at or utc_now_iso()

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM files WHERE source = ? AND relative_path = ?",
            (src, rel),
        ).fetchone()
        if row is None:
            raise ValueError("path is not a catalog row")
        conn.execute(
            "UPDATE files SET sharpness = ?, sharpness_at = ?, sharpness_backend = ? "
            "WHERE id = ?",
            (round(value, 3), stamp, label, row["id"]),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "source": src,
        "relative_path": rel,
        "sharpness": round(value, 3),
        "sharpness_at": stamp,
        "sharpness_backend": label,
    }


def _cull_folder_source(
    conn: sqlite3.Connection, folder: Path
) -> tuple[str, str] | None:
    """Scanned root that holds ``folder``: ``(source, folder prefix)``.

    Only roots recorded by a scan run count.  The deepest matching root wins;
    a tie keeps the source scanned most recently.  None when no scanned root
    holds the folder.
    """
    rows = conn.execute(
        "SELECT source, root_path FROM scan_runs "
        "WHERE root_path IS NOT NULL AND root_path NOT LIKE 'shard:%' "
        "ORDER BY started_at DESC, id DESC"
    ).fetchall()
    best: tuple[int, str, str] | None = None
    seen: set[str] = set()
    for row in rows:
        source = str(row["source"] or "").strip()
        if not source or source in seen:
            continue
        root_text = str(row["root_path"] or "").strip()
        if not root_text or is_shard_marker(root_text):
            continue
        # Only a usable root claims the source, so an empty root cannot
        # shadow an older good scan of the same source.
        seen.add(source)
        try:
            root = Path(root_text).expanduser().resolve()
        except OSError:
            continue
        try:
            rel = folder.relative_to(root)
        except ValueError:
            continue
        depth = len(root.parts)
        if best is None or depth > best[0]:
            prefix = "" if rel == Path(".") else rel.as_posix()
            best = (depth, source, prefix)
    if best is None:
        return None
    return best[1], best[2]


def cull_marks_for_paths(
    path: str | Path | None = None,
    *,
    folder: str | Path,
    relative_paths: list[str] | tuple[str, ...],
) -> dict[str, str]:
    """Read-only: catalog keep/reject marks for frames under ``folder`` (GSD-321).

    ``relative_paths`` are relative to ``folder``, the same paths the
    sessionizer plans from.  The folder must sit inside a scanned root; that
    root's prefix is joined onto each frame path to make the catalog key.
    Returns only marked frames (``keep`` or ``reject``), keyed by the frame
    path as given.  Empty when the catalog is missing or the folder is outside
    every scanned root.  Never writes to the catalog.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    if not db_path.is_file() or not relative_paths:
        return {}
    _, version, _ = _inspect(db_path)
    if version is None:
        return {}
    folder_path = Path(folder).expanduser().resolve()
    conn = connect(db_path)
    try:
        hit = _cull_folder_source(conn, folder_path)
        if hit is None:
            return {}
        source, prefix = hit
        by_catalog_rel: dict[str, list[str]] = {}
        for rel in relative_paths:
            given = str(rel or "")
            if not given:
                continue
            cat_rel = f"{prefix}/{Path(given).as_posix()}" if prefix else Path(given).as_posix()
            try:
                cat_rel = _clean_catalog_relative(cat_rel)
            except ValueError:
                continue
            by_catalog_rel.setdefault(cat_rel, []).append(given)
        out: dict[str, str] = {}
        keys = sorted(by_catalog_rel)
        for start in range(0, len(keys), 400):
            batch = keys[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                "SELECT relative_path, cull_state FROM files "
                f"WHERE source = ? AND relative_path IN ({placeholders})",
                [source, *batch],
            ).fetchall()
            for row in rows:
                state = row["cull_state"] or None
                if state not in CULL_STATES:
                    continue
                for given in by_catalog_rel.get(str(row["relative_path"]), []):
                    out[given] = state
        return out
    finally:
        conn.close()


def _cull_frame(row: dict[str, Any]) -> dict[str, Any]:
    resolved = resolve_date(row)
    trusted = is_trusted_date(resolved) if resolved.dt else False
    return {
        "source": row["source"],
        "relative_path": row["relative_path"],
        "filename": row["filename"],
        "folder": row.get("folder"),
        "frame_class": row["frame_class"],
        "extension": row.get("extension"),
        "size_bytes": int(row.get("size_bytes") or 0),
        "dt": resolved.dt,
        "date_source": resolved.source,
        "date_label": date_source_label(resolved.source),
        "date_trusted": trusted,
        "date_fallback": resolved.dt is not None and not trusted,
        "confidence": resolved.confidence,
        "confidence_label": resolved.label,
        "user_corrected": resolved.source in USER_SOURCES,
        "cull_state": row.get("cull_state") or None,
        "cull_marked_at": row.get("cull_marked_at"),
        "cull_mark_source": row.get("cull_mark_source"),
        "sharpness": row.get("sharpness"),
        "sharpness_at": row.get("sharpness_at"),
        "sharpness_backend": row.get("sharpness_backend"),
        "session_ref": row.get("session_ref") or None,
        "dupe_action": row.get("dupe_action") or None,
        "dupe_marked_at": row.get("dupe_marked_at"),
        "sha256": row.get("sha256") or None,
    }


_LIBRARY_STATES = ("all", "unmarked", "keep", "reject")
_LIBRARY_DUPE_STATES = ("all", "unmarked", "keep", "delete")
_DUPES_SUBQUERY = (
    "sha256 IN (SELECT sha256 FROM files WHERE is_stub = 0 "
    f"AND {LIVE_FILES} "
    "AND sha256 IS NOT NULL AND sha256 <> '' "
    "GROUP BY sha256 HAVING COUNT(*) > 1)"
)
_LIBRARY_FORMATS = (
    "raw",
    "jpeg",
    "tiff",
    "png",
    "heic",
    "image",
    "video",
    "stub",
    "other",
)
LIBRARY_PAGE_SIZE = 60
LIBRARY_MAX_PAGE_SIZE = 200


def catalog_library(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
    month_day: str | None = None,
    filename: str | None = None,
    frame_class: str | None = None,
    state: str = "all",
    page: int = 1,
    page_size: int = LIBRARY_PAGE_SIZE,
    sort: str = "date",
    soft_threshold: float | None = None,
    no_session: bool = False,
    dupes_only: bool = False,
    dupe_state: str = "all",
) -> dict[str, Any]:
    """Page over the scanned catalog with filters and state counts (GSD-320).

    The same filter runs three times: the total, the counts by cull state for
    the header line, and one LIMIT/OFFSET page of frames.  A 12k-file month
    never renders at once.  ``month`` is a folder month (YYYY-MM), ``month_day``
    is a capture day (MM-DD) across years, ``state`` is all/unmarked/keep/reject.
    The month filter reads ``folder_year_month`` only, so files whose folder
    names no month (root-level folders like ``tommy``, ``1969/0001-12-iron_dragon``)
    never match it (GSD-336); reach them by filename search or by capture date
    (``month_day``) instead.
    ``sort`` is date (default), softest, sharpest or size; unscored rows sort last
    (GSD-88).  Each frame gets ``looks_soft`` when its sharpness is under
    ``soft_threshold``; the score is only a hint and never changes a mark.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    try:
        page = int(page)
        page_size = int(page_size)
    except (TypeError, ValueError) as exc:
        raise ValueError("page and page_size want integers") from exc
    if page < 1:
        raise ValueError("page must be >= 1")
    if page_size < 1 or page_size > LIBRARY_MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {LIBRARY_MAX_PAGE_SIZE}")
    state_word = str(state or "all").strip().lower() or "all"
    if state_word not in _LIBRARY_STATES:
        raise ValueError("state wants all, unmarked, keep or reject")
    dupe_word = str(dupe_state or "all").strip().lower() or "all"
    if dupe_word not in _LIBRARY_DUPE_STATES:
        raise ValueError("dupe_state wants all, unmarked, keep or delete")
    sort_word = str(sort or "date").strip().lower() or "date"
    if sort_word not in LIBRARY_SORTS:
        raise ValueError("sort wants date, softest, sharpest or size")
    threshold = (
        float(SHARPNESS_SOFT_THRESHOLD) if soft_threshold is None else float(soft_threshold)
    )
    if not math.isfinite(threshold):
        raise ValueError("soft_threshold wants a finite number")

    month_param: str | None = None
    if month:
        try:
            parsed = datetime.strptime(month, "%Y-%m")
        except ValueError as exc:
            raise ValueError("month wants YYYY-MM") from exc
        month_param = f"{parsed.year:04d}-{parsed.month:02d}"
    day_param: str | None = None
    if month_day:
        day_param = normalize_month_day(month_day)
    fmt_param: str | None = None
    if frame_class:
        fmt_param = str(frame_class).strip().lower()
        if fmt_param not in _LIBRARY_FORMATS:
            raise ValueError("format wants a frame class such as raw or jpeg")
    name_param: str | None = None
    if filename and str(filename).strip():
        name_param = str(filename).strip()[:200]

    filters = {
        "source": source,
        "month": month_param,
        "month_day": day_param,
        "filename": name_param,
        "frame_class": fmt_param,
        "state": state_word,
        "sort": sort_word,
        "no_session": bool(no_session),
        "dupes_only": bool(dupes_only),
        "dupe_state": dupe_word,
    }

    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "filters": filters,
            "total": 0,
            "counts": {"unmarked": 0, "keep": 0, "reject": 0},
            "page": page,
            "page_size": page_size,
            "pages": 0,
            "has_more": False,
            "sort": sort_word,
            "soft_threshold": threshold,
            "frames": [],
        }

    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        clauses: list[str] = []
        qparams = list(params)
        if source:
            clauses.append("source = ?")
            qparams.append(source)
        if month_param:
            clauses.append("folder_year_month = ?")
            qparams.append(month_param)
        if no_session:
            # "Not in a shoot" month tabs: only frames no session references.
            clauses.append("session_ref IS NULL")
        if dupes_only:
            # Library duplicates switch (GSD-346): only files with at least
            # one sha256-confirmed twin anywhere in the catalog.
            clauses.append("sha256 IS NOT NULL AND sha256 <> ''")
            clauses.append(_DUPES_SUBQUERY)
            if dupe_word == "all":
                # Duplicate review pass: once any copy of a set is queued for
                # deletion the whole set is decided, so it leaves the grid and
                # the pass empties as the owner works. The explicit
                # dupe_state filters below still let them browse decided sets.
                clauses.append(
                    "sha256 NOT IN (SELECT sha256 FROM files "
                    "WHERE dupe_action = 'delete' AND is_stub = 0 "
                    "AND sha256 IS NOT NULL AND sha256 <> '')"
                )
        if dupe_word == "delete":
            clauses.append("dupe_action = 'delete'")
        elif dupe_word == "keep":
            clauses.append("dupe_action = 'keep'")
        elif dupe_word == "unmarked":
            clauses.append("(dupe_action IS NULL OR dupe_action = '')")
        if day_param:
            clauses.append("substr(resolved_dt, 6, 5) = ?")
            qparams.append(day_param)
        if fmt_param:
            clauses.append("frame_class = ?")
            qparams.append(fmt_param)
        if name_param:
            escaped = (
                name_param.lower()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            clauses.append("lower(COALESCE(filename, '')) LIKE ? ESCAPE '\\'")
            qparams.append(f"%{escaped}%")
        base_where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        counts_row = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN cull_state = 'keep' THEN 1 ELSE 0 END), 0) AS keep,
                   COALESCE(SUM(CASE WHEN cull_state = 'reject' THEN 1 ELSE 0 END), 0) AS reject,
                   COALESCE(SUM(CASE WHEN cull_state IS NULL OR cull_state NOT IN ('keep', 'reject')
                       THEN 1 ELSE 0 END), 0) AS unmarked
            FROM ({sub}) {base_where}
            """,
            qparams,
        ).fetchone()
        total = int(counts_row["total"])
        counts = {
            "unmarked": int(counts_row["unmarked"]),
            "keep": int(counts_row["keep"]),
            "reject": int(counts_row["reject"]),
        }
        dupe_queue = None
        if dupes_only or dupe_word != "all":
            qrow = conn.execute(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS b "
                f"FROM ({sub}) {base_where}",
                qparams,
            ).fetchone()
            dupe_queue = {"files": int(qrow["n"]), "bytes": int(qrow["b"])}

        page_clauses = list(clauses)
        page_params = list(qparams)
        if state_word == "keep":
            page_clauses.append("cull_state = 'keep'")
        elif state_word == "reject":
            page_clauses.append("cull_state = 'reject'")
        elif state_word == "unmarked":
            page_clauses.append(
                "(cull_state IS NULL OR cull_state NOT IN ('keep', 'reject'))"
            )
        page_where = ("WHERE " + " AND ".join(page_clauses)) if page_clauses else ""
        state_total = (
            total
            if state_word == "all"
            else counts[state_word]
        )
        pages = (state_total + page_size - 1) // page_size if state_total else 0
        offset = (page - 1) * page_size
        order = "COALESCE(resolved_dt, ''), source, relative_path"
        if sort_word == "softest":
            order = "(sharpness IS NULL), sharpness ASC, " + order
        elif sort_word == "sharpest":
            order = "(sharpness IS NULL), sharpness DESC, " + order
        elif sort_word == "size":
            # Largest files first so videos/RAWs get deduped before thumbnails.
            # Duplicate copies share a byte size, so size-then-sha keeps every
            # set contiguous: the biggest reclaimable sets land at the top.
            order = "(size_bytes IS NULL), size_bytes DESC, COALESCE(sha256, ''), relative_path"
        rows = conn.execute(
            f"""
            SELECT * FROM ({sub}) {page_where}
            ORDER BY {order}
            LIMIT ? OFFSET ?
            """,
            [*page_params, page_size, offset],
        ).fetchall()
        frames = [_cull_frame(dict(row)) for row in rows]
        for frame in frames:
            score = frame.get("sharpness")
            frame["looks_soft"] = bool(score is not None and float(score) < threshold)
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "filters": filters,
            "total": total,
            "counts": counts,
            "page": page,
            "page_size": page_size,
            "pages": pages,
            "has_more": offset + len(frames) < state_total,
            "dupe_queue": dupe_queue,
            "sort": sort_word,
            "soft_threshold": threshold,
            "frames": frames,
        }
    finally:
        conn.close()


CATALOG_STILL_LIMIT = 20000


def _synthesized_catalog_dt(row: dict[str, Any]) -> str:
    """Best folder-derived datetime for a row with no resolved date.

    Undated phone exports (e.g. ``IMG_4073.HEIC`` in a ``2022/01`` folder)
    carry no EXIF/filename/folder datetime at all; the folder month is the
    honest approximation left — first of the month, ordered by filename.
    Falls back to a year found in the folder path, else ``""``.
    """
    ym = str(row.get("folder_year_month") or "")
    if re.fullmatch(r"\d{4}-\d{2}", ym):
        return f"{ym}-01T00:00:00"
    match = re.search(r"(?<!\d)(\d{4})(?!\d)", str(row.get("folder") or ""))
    if match and 1900 <= int(match.group(1)) <= 2100:
        return f"{match.group(1)}-01-01T00:00:00"
    return ""


def _cull_frames_with_dt_fallback(rows: list[Any]) -> list[dict[str, Any]]:
    """``_cull_frame`` each row, synthesizing a folder-month date where the
    catalog has none, sorted by (dt, relative_path)."""
    frames: list[dict[str, Any]] = []
    for row in rows:
        raw = dict(row)
        frame = _cull_frame(raw)
        if not frame.get("dt"):
            synth = _synthesized_catalog_dt(raw)
            if synth:
                frame["dt"] = synth
                frame["date_source"] = "folder"
        frames.append(frame)
    frames.sort(key=lambda f: (f.get("dt") or "", f["relative_path"]))
    return frames


def catalog_still_frames(
    path: str | Path | None = None,
    *,
    source: str,
    prefix: str = "",
) -> list[dict[str, Any]]:
    """Still frames under one catalog source + folder prefix, capture order.

    Backs the sessionizer's catalog mode: the web server may run where the
    scanned NAS root is not a local folder, so listing/creation work from
    catalog rows (resolved capture date, relative path) instead of walking
    the filesystem.  ``prefix`` is a catalog relative folder (``""`` = the
    whole source).  Undated stills get a folder-month date; stills with
    neither a resolved date nor a folder month are excluded.  Raises
    ``ValueError`` for a traversal-ish prefix or a prefix holding more
    than ``CATALOG_STILL_LIMIT`` stills.
    """
    prefix = str(prefix or "").strip("/").strip()
    if prefix:
        parts = prefix.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("bad catalog prefix")
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return []
    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        clauses = [
            "source = ?",
            "frame_class IN ('raw', 'jpeg', 'tiff', 'png', 'heic', 'image')",
        ]
        qparams = [*params, source]
        if prefix:
            escaped = (
                prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            clauses.append(
                "(relative_path = ? OR relative_path LIKE ? ESCAPE '\\')"
            )
            qparams.extend([prefix, f"{escaped}/%"])
        where = "WHERE " + " AND ".join(clauses)
        rows = conn.execute(
            f"""
            SELECT * FROM ({sub}) {where}
            ORDER BY COALESCE(NULLIF(resolved_dt, ''), folder_year_month) ASC,
                     relative_path ASC
            LIMIT ?
            """,
            [*qparams, CATALOG_STILL_LIMIT + 1],
        ).fetchall()
    finally:
        conn.close()
    if len(rows) > CATALOG_STILL_LIMIT:
        raise ValueError(
            f"more than {CATALOG_STILL_LIMIT} still frames under {source}:{prefix} "
            "— narrow the selection to one folder"
        )
    frames = _cull_frames_with_dt_fallback(rows)
    return [f for f in frames if f.get("dt")]


def catalog_frames_for_paths(
    path: str | Path | None = None,
    *,
    source: str,
    relative_paths: list[str],
) -> list[dict[str, Any]]:
    """The catalog stills at exactly these paths, in capture order.

    Backs explicit-selection session creation: the caller names the frames,
    this returns those frames (and only those), sorted by resolved capture
    date then relative path.  Raises ``ValueError`` for a bad path, an
    empty selection, or paths that are not catalog stills in ``source``.
    """
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in relative_paths or []:
        rel = str(raw or "")
        parts = rel.split("/")
        if (
            not rel
            or "\x00" in rel
            or "\\" in rel
            or rel.startswith("/")
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise ValueError(f"bad catalog path: {rel!r}")
        if rel not in seen:
            seen.add(rel)
            wanted.append(rel)
    if not wanted:
        raise ValueError("no frames selected")
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    conn = connect(db_path)
    try:
        sub, params = _resolved_rows_cte("WHERE is_stub = 0", [])
        placeholders = ", ".join("?" for _ in wanted)
        rows = conn.execute(
            f"""
            SELECT * FROM ({sub})
            WHERE source = ?
              AND frame_class IN ('raw', 'jpeg', 'tiff', 'png', 'heic', 'image')
              AND relative_path IN ({placeholders})
            ORDER BY COALESCE(NULLIF(resolved_dt, ''), folder_year_month) ASC,
                     relative_path ASC
            """,
            [*params, source, *wanted],
        ).fetchall()
    finally:
        conn.close()
    frames = _cull_frames_with_dt_fallback(rows)
    found = {f["relative_path"] for f in frames}
    missing = [rel for rel in wanted if rel not in found]
    if missing:
        raise ValueError(
            "selected frames are not catalog stills in this source: "
            + ", ".join(missing[:5])
        )
    undated = [f["relative_path"] for f in frames if not f.get("dt")]
    if undated:
        raise ValueError(
            "selected frames have no capture date in the catalog and no "
            "folder month to derive one from: " + ", ".join(undated[:5])
        )
    return frames


def _scope_clause(
    *,
    source: str | None,
    month: str | None,
    paths: list[str] | None,
    session_ref: str | None,
) -> tuple[list[str], list[Any], dict[str, Any]]:
    clauses: list[str] = ["is_stub = 0", LIVE_FILES]
    params: list[Any] = []
    scope: dict[str, Any] = {
        "source": source,
        "month": month,
        "paths": list(paths or []),
        "session": session_ref,
    }
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if month is not None:
        try:
            parsed = datetime.strptime(month, "%Y-%m")
        except ValueError as e:
            raise ValueError("month wants YYYY-MM") from e
        normalized = f"{parsed.year:04d}-{parsed.month:02d}"
        scope["month"] = normalized
        clauses.append("folder_year_month = ?")
        params.append(normalized)
    if paths:
        prefix_clauses = []
        for raw in paths:
            prefix = str(raw).strip().lstrip("/")
            if not prefix:
                raise ValueError("path prefix must not be empty")
            if not prefix.endswith("/"):
                prefix += "/"
            prefix_clauses.append(
                "(relative_path = ? OR substr(relative_path, 1, ?) = ?)"
            )
            params.extend([prefix.rstrip("/"), len(prefix), prefix])
        clauses.append("(" + " OR ".join(prefix_clauses) + ")")
    if session_ref is not None:
        clauses.append("session_ref = ?")
        params.append(session_ref)
    return clauses, params, scope


def _mirror_session_offset(session_dir: str | Path, offset_seconds: int) -> dict[str, Any]:
    from datetime import timedelta as _td

    from .session import load_session, save_session

    session = load_session(session_dir)
    previous = int(session.dt_offset_seconds or 0)
    total = previous + int(offset_seconds)
    session.dt_offset_seconds = total
    if session.original_first_dt:
        base = parse_dt(session.original_first_dt)
        session.corrected_first_dt = (
            base + _td(seconds=total)
        ).strftime("%Y-%m-%dT%H:%M:%S")
    session.date_correction_source = "user-uniform"
    session.date_correction_confidence = 1.0
    save_session(session)
    return {
        "path": str(session.root()),
        "previous_offset_seconds": previous,
        "dt_offset_seconds": total,
        "corrected_first_dt": session.corrected_first_dt,
        "date_correction_source": session.date_correction_source,
        "date_correction_confidence": session.date_correction_confidence,
    }


def apply_uniform_offset(
    path: str | Path | None = None,
    *,
    offset_seconds: int,
    source: str | None = None,
    month: str | None = None,
    paths: list[str] | None = None,
    session_path: str | Path | None = None,
) -> dict[str, Any]:
    """Apply one uniform datetime offset to a scoped set of catalog rows.

    Scope is a session, a folder-month, and/or explicit path prefixes; at
    least one is required.  Writes ``corrected_dt`` / ``corrected_source =
    'user-uniform'`` / confidence into the catalog and mirrors the offset into
    ``session.yaml``'s ``dt_offset_seconds`` when a session is given.  Originals
    are never read from or written to.
    """
    if int(offset_seconds) == 0:
        raise ValueError("offset must be non-zero seconds")
    if month is None and not paths and session_path is None:
        raise ValueError("give a scope: --session, --month, or --path")

    session_ref: str | None = None
    if session_path is not None:
        session_ref = str(Path(session_path).expanduser().resolve())

    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise CatalogError(f"catalog not initialized: {db_path} (run `photo catalog init`)")

    clauses, params, scope = _scope_clause(
        source=source, month=month, paths=paths, session_ref=session_ref
    )
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT id, source, relative_path, corrected_dt, corrected_source,
                   exif_dt, filename_dt, folder_dt, confidence
            FROM files WHERE {' AND '.join(clauses)}
            ORDER BY source, relative_path
            """,
            params,
        ).fetchall()
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            resolved = resolve_date(record)
            if resolved.dt is None:
                skipped.append(
                    {"source": record["source"], "relative_path": record["relative_path"]}
                )
                continue
            new_dt = resolve_dt(resolved.dt, int(offset_seconds))
            conn.execute(
                """
                UPDATE files
                SET corrected_dt = ?, corrected_source = 'user-uniform',
                    confidence = 1.0, date_confidence_label = 'high',
                    updated_at = ?
                WHERE id = ?
                """,
                (new_dt, utc_now_iso(), record["id"]),
            )
            updated.append(
                {
                    "source": record["source"],
                    "relative_path": record["relative_path"],
                    "previous_dt": resolved.dt,
                    "previous_source": resolved.source,
                    "corrected_dt": new_dt,
                    "corrected_source": "user-uniform",
                    "confidence": 1.0,
                }
            )
        conn.commit()
    finally:
        conn.close()

    session_info = None
    if session_path is not None:
        session_info = _mirror_session_offset(session_path, int(offset_seconds))

    return {
        "db": str(db_path),
        "offset_seconds": int(offset_seconds),
        "scope": scope,
        "updated": len(updated),
        "skipped_undated": skipped,
        "frames": updated[:100],
        "session": session_info,
        "originals_touched": False,
    }


def _find_frame_rows(
    conn: sqlite3.Connection, frame: str, source: str | None
) -> list[sqlite3.Row]:
    columns = (
        "id, source, relative_path, filename, corrected_dt, corrected_source, "
        "exif_dt, filename_dt, folder_dt, confidence"
    )
    frame_text = str(frame).strip()
    if not frame_text:
        raise ValueError("--frame needs a path")
    source_sql = " AND source = ?" if source is not None else ""
    source_params: list[Any] = [source] if source is not None else []

    exact = conn.execute(
        f"SELECT {columns} FROM files WHERE relative_path = ?{source_sql}",
        [frame_text.lstrip("/"), *source_params],
    ).fetchall()
    if len(exact) == 1:
        return list(exact)
    if len(exact) > 1:
        raise CatalogError(
            f"frame path matches {len(exact)} rows; pass --source to disambiguate"
        )

    name = Path(frame_text).name
    candidates = conn.execute(
        f"SELECT {columns} FROM files WHERE filename = ?{source_sql}"
        f" AND ? LIKE '%/' || relative_path",
        [name, *source_params, frame_text.lstrip("/")],
    ).fetchall()
    if not candidates:
        raise CatalogError(f"frame not found in catalog: {frame_text}")
    if len(candidates) > 1:
        matches = ", ".join(f"{r['source']}:{r['relative_path']}" for r in candidates[:5])
        raise CatalogError(f"frame path is ambiguous ({matches}); pass --source")
    return [candidates[0]]


def apply_frame_correction(
    path: str | Path | None = None,
    *,
    frame: str,
    corrected_dt: str,
    source: str | None = None,
    confidence: float = 1.0,
    session_path: str | Path | None = None,
) -> dict[str, Any]:
    """Override one frame's date in the catalog (and session manifest if given).

    Stores ``corrected_dt`` with ``corrected_source = 'user-frame'`` and the
    confidence; never rewrites EXIF in originals.
    """
    normalized = normalize_dt(corrected_dt)
    if normalized is None:
        raise ValueError(
            f"bad corrected datetime {corrected_dt!r}: want 'YYYY-MM-DD HH:MM[:SS]'"
        )
    if not 0.0 <= float(confidence) <= 1.0:
        raise ValueError("confidence must be between 0 and 1")

    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise CatalogError(f"catalog not initialized: {db_path} (run `photo catalog init`)")

    conn = connect(db_path)
    try:
        rows = _find_frame_rows(conn, frame, source)
        target = dict(rows[0])
        previous = resolve_date(target)
        conn.execute(
            """
            UPDATE files
            SET corrected_dt = ?, corrected_source = 'user-frame',
                confidence = ?, date_confidence_label = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                normalized,
                float(confidence),
                confidence_label(float(confidence)),
                utc_now_iso(),
                target["id"],
            ),
        )
        conn.commit()
    finally:
        conn.close()

    session_info = None
    if session_path is not None:
        from .session import load_session, save_session

        session = load_session(session_path)
        stem = Path(frame).stem
        session.frame_corrections[stem] = {
            "corrected_dt": normalized,
            "source": "user-frame",
            "confidence": float(confidence),
            "relative_path": target["relative_path"],
        }
        save_session(session)
        session_info = {
            "path": str(session.root()),
            "stem": stem,
            "frame_corrections": len(session.frame_corrections),
        }

    return {
        "db": str(db_path),
        "updated": 1,
        "frame": {
            "source": target["source"],
            "relative_path": target["relative_path"],
            "filename": target["filename"],
            "previous_dt": previous.dt,
            "previous_source": previous.source,
            "corrected_dt": normalized,
            "corrected_source": "user-frame",
            "confidence": float(confidence),
            "confidence_label": confidence_label(float(confidence)),
        },
        "session": session_info,
        "originals_touched": False,
    }


def format_months_by_date_human(months: dict[str, Any]) -> str:
    if not months["initialized"]:
        return f"catalog:  {months['path']}\nmonths:   not initialized (run `photo catalog init`)\n"
    lines = [f"catalog:  {months['path']}"]
    if months["source"]:
        lines.append(f"source:   {months['source']}")
    if not months["months"]:
        lines.append("months:   (none)")
    for entry in months["months"]:
        lines.append(
            f"  {entry['month']}: files={entry['files']} images={entry['images']} "
            f"videos={entry['videos']} bytes={entry['bytes']}"
        )
    if months.get("undated"):
        lines.append(f"  undated: files={months['undated']}")
    return "\n".join(lines)


def format_on_this_day_human(otd: dict[str, Any]) -> str:
    if not otd["initialized"]:
        return f"catalog:  {otd['path']}\non-this-day: not initialized (run `photo catalog init`)\n"
    lines = [f"catalog:  {otd['path']}", f"day:      {otd['month_day']} ({otd['total']} files)"]
    for group in otd["groups"]:
        lines.append(f"  {group['date']}: files={group['files']}")
        for frame in group["frames"]:
            lines.append(
                f"    {frame['source']}:{frame['relative_path']} dt={frame['dt']} "
                f"src={frame['date_source']} conf={frame['confidence']}"
            )
    return "\n".join(lines)


def format_strip_human(strip: dict[str, Any]) -> str:
    if not strip["initialized"]:
        return f"catalog:  {strip['path']}\nstrip:    not initialized (run `photo catalog init`)\n"
    lines = [f"catalog:  {strip['path']}", f"selected: {strip['selected_day']}"]
    for day in strip["days"]:
        lines.append(
            f"  {day['role']} {day['date']}: files={day['count']}"
            + (" (truncated)" if day["truncated"] else "")
        )
        for frame in day["frames"]:
            flag = "*" if frame["user_corrected"] else " "
            lines.append(
                f"   {flag} {frame['source']}:{frame['relative_path']} "
                f"dt={frame['dt']} src={frame['date_source']} conf={frame['confidence']}"
            )
    return "\n".join(lines)


def format_correction_human(result: dict[str, Any]) -> str:
    lines = [f"catalog:  {result['db']}"]
    if "frame" in result:
        frame = result["frame"]
        lines.append(
            f"frame:    {frame['source']}:{frame['relative_path']} "
            f"{frame['previous_dt']} ({frame['previous_source']}) -> "
            f"{frame['corrected_dt']} ({frame['corrected_source']}, "
            f"confidence={frame['confidence']})"
        )
    else:
        lines.append(
            f"offset:   {result['offset_seconds']:+d}s "
            f"updated={result['updated']} skipped_undated={len(result['skipped_undated'])}"
        )
    if result.get("session"):
        session = result["session"]
        if "dt_offset_seconds" in session:
            lines.append(
                f"session:  {session['path']} dt_offset_seconds="
                f"{session['previous_offset_seconds']} -> {session['dt_offset_seconds']}"
            )
        else:
            lines.append(
                f"session:  {session['path']} frame_corrections={session['frame_corrections']}"
            )
    lines.append("originals: untouched (EXIF never rewritten)")
    return "\n".join(lines)


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, sort_keys=False)


# --------------------------------------------------------------------------
# GSD-294: month aggregates and processing-queue views
# --------------------------------------------------------------------------

MONTH_SORT_KEYS = ("bytes", "count", "files")
FILE_SORT_KEYS = ("size", "date")
DEFAULT_FILES_LIMIT = 50


def _month_label(row_year_month: str | None, row_year: int | None, folder: str | None) -> str | None:
    """Folder-month label for one physical folder.

    Prefer the scanner's parsed ``folder_year_month``; fall back to the last
    path component (``2020/03`` -> ``2020-03``) when the folder name did not
    carry a full ``YYYY-MM`` token.
    """
    if row_year_month:
        return row_year_month
    if row_year is None or not folder:
        return None
    tail = str(folder).rsplit("/", 1)[-1]
    digits = tail.split("-")[-1]
    if digits.isdigit() and 1 <= int(digits) <= 12:
        return f"{int(row_year):04d}-{int(digits):02d}"
    return None


def _gb(n_bytes: int) -> float:
    return round(n_bytes / 1_000_000_000, 3)


def catalog_months(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    sort: str = "bytes",
) -> dict[str, Any]:
    """One row per folder-month: size, file count, per-format counts, capture months.

    ``folder_month`` is the physical folder the files sit in (the download /
    process / delete unit).  ``capture_month`` is derived from the corrected
    date when one is known, and stays a separate column.
    """
    if sort not in MONTH_SORT_KEYS:
        raise CatalogError(
            f"unknown sort key {sort!r} (choose from {', '.join(MONTH_SORT_KEYS)})"
        )
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "sort": sort,
            "totals": {"months": 0, "files": 0, "bytes": 0, "gb": 0.0},
            "months": [],
        }

    clauses: list[str] = [LIVE_FILES]
    params: list[Any] = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT source,
                COALESCE(folder, '') AS folder,
                MAX(folder_year) AS folder_year,
                MAX(folder_year_month) AS folder_year_month,
                COUNT(*) AS files,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND frame_class NOT IN ('other', 'video') THEN 1 ELSE 0 END), 0) AS images,
                COALESCE(SUM(size_bytes), 0) AS bytes,
                MIN(CASE WHEN is_stub = 0 AND corrected_dt IS NOT NULL AND corrected_dt != ''
                    THEN substr(corrected_dt, 1, 7) END) AS capture_month_min,
                MAX(CASE WHEN is_stub = 0 AND corrected_dt IS NOT NULL AND corrected_dt != ''
                    THEN substr(corrected_dt, 1, 7) END) AS capture_month_max,
                COALESCE(SUM(CASE WHEN is_stub = 0 AND corrected_dt IS NOT NULL AND corrected_dt != ''
                    THEN 1 ELSE 0 END), 0) AS capture_known
            FROM files {where}
            GROUP BY source, COALESCE(folder, '')
            """,
            params,
        ).fetchall()

        fmt_rows = conn.execute(
            f"""
            SELECT source, COALESCE(folder, '') AS folder,
                COALESCE(NULLIF(lower(extension), ''), '(none)') AS ext,
                COUNT(*) AS files
            FROM files {where}
            GROUP BY source, COALESCE(folder, ''), ext
            ORDER BY files DESC, ext
            """,
            params,
        ).fetchall()

        formats: dict[tuple[str, str], dict[str, int]] = {}
        for row in fmt_rows:
            formats.setdefault((row["source"], row["folder"]), {})[row["ext"]] = int(row["files"])

        months: list[dict[str, Any]] = []
        for row in rows:
            files = int(row["files"])
            images = int(row["images"])
            nbytes = int(row["bytes"])
            known = int(row["capture_known"])
            months.append(
                {
                    "folder_month": _month_label(
                        row["folder_year_month"], row["folder_year"], row["folder"]
                    ),
                    "folder": row["folder"],
                    "source": row["source"],
                    "files": files,
                    "images": images,
                    "bytes": nbytes,
                    "gb": _gb(nbytes),
                    "gib": round(nbytes / (1024**3), 3),
                    "by_format": formats.get((row["source"], row["folder"]), {}),
                    "capture_month_min": row["capture_month_min"],
                    "capture_month_max": row["capture_month_max"],
                    "capture_known_files": known,
                    "capture_unknown_files": files - known,
                }
            )

        key = {
            "bytes": lambda m: m["bytes"],
            "count": lambda m: m["images"],
            "files": lambda m: m["files"],
        }[sort]
        months.sort(key=lambda m: (-key(m), m["folder_month"] or "", m["folder"]))

        total_bytes = sum(m["bytes"] for m in months)
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "sort": sort,
            "totals": {
                "months": len(months),
                "files": sum(m["files"] for m in months),
                "bytes": total_bytes,
                "gb": _gb(total_bytes),
            },
            "months": months,
        }
    finally:
        conn.close()


def catalog_files(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
    capture_month: str | None = None,
    sort: str = "size",
    limit: int = DEFAULT_FILES_LIMIT,
) -> dict[str, Any]:
    """Drill-down listing of files, keyed on folder-month by default."""
    if sort not in FILE_SORT_KEYS:
        raise CatalogError(f"unknown sort key {sort!r} (choose from {', '.join(FILE_SORT_KEYS)})")
    if limit < 0:
        raise CatalogError("limit must be zero or greater")
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "source": source,
            "month": month,
            "capture_month": capture_month,
            "sort": sort,
            "limit": limit,
            "total_matching": 0,
            "files": [],
        }

    clauses: list[str] = [LIVE_FILES]
    params: list[Any] = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if month is not None:
        year = month.split("-", 1)[0]
        clauses.append("(folder_year_month = ? OR folder_year = ?)")
        params.extend([month, int(year) if year.isdigit() else -1])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT source, relative_path, filename, extension, frame_class, is_stub,
                size_bytes, corrected_dt, corrected_source, folder,
                folder_year, folder_month, folder_year_month
            FROM files {where}
            """,
            params,
        ).fetchall()

        entries: list[dict[str, Any]] = []
        for row in rows:
            if month is not None:
                label = _month_label(row["folder_year_month"], row["folder_year"], row["folder"])
                if label != month:
                    continue
            cap = (row["corrected_dt"] or "")[:7] or None
            if capture_month is not None and cap != capture_month:
                continue
            size = int(row["size_bytes"] or 0)
            entries.append(
                {
                    "source": row["source"],
                    "relative_path": row["relative_path"],
                    "filename": row["filename"],
                    "extension": (row["extension"] or "").lower() or None,
                    "frame_class": row["frame_class"],
                    "is_stub": bool(row["is_stub"]),
                    "size_bytes": size,
                    "gb": _gb(size),
                    "folder_month": _month_label(
                        row["folder_year_month"], row["folder_year"], row["folder"]
                    ),
                    "capture_month": cap,
                    "corrected_dt": row["corrected_dt"],
                }
            )

        if sort == "size":
            entries.sort(key=lambda e: (-e["size_bytes"], e["relative_path"]))
        else:
            entries.sort(
                key=lambda e: (e["corrected_dt"] is None, e["corrected_dt"] or "", e["relative_path"])
            )

        total = len(entries)
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "source": source,
            "month": month,
            "capture_month": capture_month,
            "sort": sort,
            "limit": limit,
            "total_matching": total,
            "files": entries[:limit],
        }
    finally:
        conn.close()


def format_months_human(payload: dict[str, Any]) -> str:
    if not payload["initialized"]:
        return f"catalog:  {payload['path']}\nmonths:   not initialized (run `photo catalog init`)\n"
    months = payload["months"]
    lines = [
        f"catalog:  {payload['path']}",
        (
            f"sort:     {payload['sort']} (desc)   months={len(months)} "
            f"files={payload['totals']['files']} total={payload['totals']['gb']:.2f} GB"
        ),
    ]
    if not months:
        lines.append("no files in catalog")
        return "\n".join(lines)
    header = ("FOLDER-MONTH", "FOLDER", "FILES", "IMAGES", "SIZE", "CAPTURE", "FORMATS")
    table = []
    for m in months:
        cap = "unknown"
        if m["capture_month_min"]:
            cap = (
                m["capture_month_min"]
                if m["capture_month_min"] == m["capture_month_max"]
                else f"{m['capture_month_min']}..{m['capture_month_max']}"
            )
        fmts = ", ".join(f"{ext}={n}" for ext, n in m["by_format"].items())
        table.append(
            (
                m["folder_month"] or "-",
                m["folder"] or ".",
                str(m["files"]),
                str(m["images"]),
                f"{m['bytes'] / 1_000_000_000:.2f} GB",
                cap,
                fmts,
            )
        )
    widths = [
        max(len(header[i]), *(len(row[i]) for row in table)) for i in range(len(header))
    ]
    for row in [header, *table]:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def months_to_csv(payload: dict[str, Any]) -> str:
    """CSV mirror of the months table: same columns as the human view, per-format counts joined."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "folder_month",
            "folder",
            "source",
            "files",
            "images",
            "bytes",
            "gb",
            "capture_month_min",
            "capture_month_max",
            "capture_known_files",
            "capture_unknown_files",
            "by_format",
        ]
    )
    for m in payload["months"]:
        writer.writerow(
            [
                m["folder_month"] or "",
                m["folder"],
                m["source"],
                m["files"],
                m["images"],
                m["bytes"],
                f"{m['bytes'] / 1_000_000_000:.2f}",
                m["capture_month_min"] or "",
                m["capture_month_max"] or "",
                m["capture_known_files"],
                m["capture_unknown_files"],
                ";".join(f"{ext}={n}" for ext, n in m["by_format"].items()),
            ]
        )
    return buf.getvalue().rstrip("\n")


def format_files_human(payload: dict[str, Any]) -> str:
    if not payload["initialized"]:
        return f"catalog:  {payload['path']}\nfiles:    not initialized (run `photo catalog init`)\n"
    lines = [
        f"catalog:  {payload['path']}",
        (
            f"scope:    month={payload['month'] or '(all)'} "
            f"capture_month={payload['capture_month'] or '(all)'} "
            f"sort={payload['sort']} limit={payload['limit']}"
        ),
        f"matching: {payload['total_matching']} (showing {len(payload['files'])})",
    ]
    if not payload["files"]:
        lines.append("no files matched")
        return "\n".join(lines)
    header = ("SIZE", "CAPTURE", "FORMAT", "FOLDER-MONTH", "PATH")
    table = []
    for f in payload["files"]:
        mb = f["size_bytes"] / 1_000_000
        table.append(
            (
                f"{mb:.1f} MB",
                f["capture_month"] or "-",
                f["extension"] or "-",
                f["folder_month"] or "-",
                f["relative_path"],
            )
        )
    widths = [max(len(header[i]), *(len(row[i]) for row in table)) for i in range(len(header))]
    for row in [header, *table]:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)
