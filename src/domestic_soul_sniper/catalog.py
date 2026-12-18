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
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .paths import DEFAULT_CATALOG

SCHEMA_VERSION = 2

CATALOG_TABLES = ("files", "scan_runs")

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

# Target schema version -> SQL script upgrading from the previous version.
MIGRATIONS: dict[int, str] = {1: _MIGRATION_V1, 2: _MIGRATION_V2}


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

        if version == 0:
            conn.execute("PRAGMA journal_mode = WAL")
        for target in range(version + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS.get(target)
            if script is None:
                raise CatalogSchemaError(f"missing migration to schema version {target}")
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {target}")
            conn.commit()

        return {
            "path": str(db_path),
            "schema_version": SCHEMA_VERSION,
            "created": bool(created),
            "previous_version": previous,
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
        return db_path, version, tables
    finally:
        conn.close()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        """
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

    clauses: list[str] = []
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

    clauses: list[str] = []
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


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, sort_keys=False)
