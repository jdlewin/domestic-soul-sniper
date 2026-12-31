"""GSD-312/GSD-346 regression: shard-merge bookkeeping must not answer lookups.

``shards._ensure_shard_run`` records synthetic ``scan_runs`` rows whose
``root_path`` is a ``shard:<source>:<chunk>:<run>`` marker.  Those rows sort as
the newest scan for a source, so every source-root resolver has to filter them
out — otherwise thumbnail/pull/dupes build a bogus path like
``shard:.../rel.jpg`` and the whole source loses its thumbnails.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from domestic_soul_sniper.catalog import (
    catalog_source_roots,
    connect,
    init_catalog,
    is_shard_marker,
)
from domestic_soul_sniper.thumbs import _row_and_root
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.dupes import _source_root

SOURCE = "Unprocessed Photos"
REAL_ROOT = "/volume1/Family Photos/Unprocessed Photos"
REL = "2016/10/IMG_6270.JPG"


def _catalog(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = connect(db)
    try:
        # Real scan first (older), then a shard marker that sorts as newest.
        conn.execute(
            "INSERT INTO scan_runs (source, root_path, started_at, status) "
            "VALUES (?, ?, '2026-12-18T00:00:00Z', 'completed')",
            (SOURCE, REAL_ROOT),
        )
        conn.execute(
            "INSERT INTO scan_runs (source, root_path, started_at, status) "
            "VALUES (?, ?, '2026-12-30T00:00:00Z', 'completed')",
            (SOURCE, f"shard:{SOURCE}:2016:b1kbrd:6@2026-12-30T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO files (source, relative_path, filename, folder, "
            "folder_year_month, size_bytes, frame_class) "
            "VALUES (?, ?, 'IMG_6270.JPG', '2016/10', '2016-10', 233311, 'jpeg')",
            (SOURCE, REL),
        )
        conn.commit()
    finally:
        conn.close()
    return db


def test_is_shard_marker_helper() -> None:
    assert is_shard_marker("shard:x:y:z")
    assert not is_shard_marker(REAL_ROOT)
    assert not is_shard_marker(None)


def test_source_roots_skips_marker(tmp_path: Path) -> None:
    db = _catalog(tmp_path)
    assert catalog_source_roots(db)[SOURCE] == REAL_ROOT


def test_thumb_root_skips_marker(tmp_path: Path) -> None:
    db = _catalog(tmp_path)
    cfg = UserConfig(
        catalog_path=str(db), archive_root=str(tmp_path / "archive"),
        nas_host="", tools={},
    )
    _row, root = _row_and_root(cfg, SOURCE, REL)
    assert root == REAL_ROOT


def test_dupes_source_root_skips_marker(tmp_path: Path) -> None:
    db = _catalog(tmp_path)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        assert _source_root(conn, SOURCE, explicit_root=None) == REAL_ROOT
    finally:
        conn.close()
