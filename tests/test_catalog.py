"""Catalog schema, config path and CLI skeleton tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from domestic_soul_sniper.catalog import (
    SCHEMA_VERSION,
    CatalogSchemaError,
    catalog_stats,
    catalog_status,
    classify_path,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig, load_config, save_config
from domestic_soul_sniper.paths import DEFAULT_CATALOG


def _insert_file(
    conn: sqlite3.Connection,
    *,
    source: str = "Family Photos",
    relative_path: str,
    size_bytes: int = 100,
) -> None:
    frame_class, container, is_stub = classify_path(relative_path)
    path = Path(relative_path)
    parts = path.parts
    year = next((int(p) for p in parts if len(p) == 4 and p.isdigit()), None)
    folder_name = next(
        (
            p
            for p in parts
            if len(p) == 7
            and p[4] == "-"
            and p[:4].isdigit()
            and p[5:].isdigit()
        ),
        "",
    )
    month = int(folder_name[5:7]) if folder_name else None
    folder_ym = f"{year:04d}-{month:02d}" if year and month else None
    conn.execute(
        """
        INSERT INTO files (
            source, relative_path, folder, filename, extension, container,
            frame_class, is_stub, size_bytes, mtime,
            folder_year, folder_month, folder_year_month
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            relative_path,
            str(path.parent),
            path.name,
            path.suffix.lower().lstrip("."),
            container,
            frame_class,
            1 if is_stub else 0,
            size_bytes,
            1_700_000_000.0,
            year,
            month,
            folder_ym,
        ),
    )


def test_init_creates_schema_on_temp_db(tmp_path: Path) -> None:
    db = tmp_path / "nested" / "catalog.db"
    result = init_catalog(db)

    assert result["created"] is True
    assert result["schema_version"] == SCHEMA_VERSION
    assert db.is_file()

    conn = sqlite3.connect(db)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == SCHEMA_VERSION

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"files", "scan_runs"}.issubset(tables)

        file_cols = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        for required in (
            "source",
            "relative_path",
            "size_bytes",
            "mtime",
            "extension",
            "container",
            "frame_class",
            "is_stub",
            "folder_year_month",
            "folder_dt",
            "folder_dt_raw",
            "filename_dt",
            "filename_dt_raw",
            "exif_dt",
            "exif_dt_raw",
            "corrected_dt",
            "corrected_source",
            "confidence",
            "sha256",
            "hashed_at",
            "session_ref",
        ):
            assert required in file_cols, required

        run_cols = {row[1] for row in conn.execute("PRAGMA table_info(scan_runs)")}
        for required in (
            "source",
            "root_path",
            "started_at",
            "finished_at",
            "status",
            "files_seen",
            "images",
            "videos",
            "stubs",
            "other_files",
            "total_bytes",
            "video_bytes",
            "stub_bytes",
        ):
            assert required in run_cols, required

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert {
            "idx_files_size",
            "idx_files_folder_year_month",
            "idx_files_corrected_month_day",
            "idx_files_sha256",
            "idx_files_session_ref",
        }.issubset(indexes)
    finally:
        conn.close()


def test_init_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    first = init_catalog(db)
    second = init_catalog(db)

    assert first["created"] is True
    assert second["created"] is False
    assert second["schema_version"] == SCHEMA_VERSION
    assert second["previous_version"] == SCHEMA_VERSION


def test_init_rejects_newer_schema_version(tmp_path: Path) -> None:
    db = tmp_path / "future.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(CatalogSchemaError):
        init_catalog(db)
    with pytest.raises(CatalogSchemaError):
        catalog_status(db)


def test_init_refuses_foreign_sqlite_file(tmp_path: Path) -> None:
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()

    with pytest.raises(CatalogSchemaError):
        init_catalog(db)


def test_status_on_missing_db_does_not_create_file(tmp_path: Path) -> None:
    db = tmp_path / "missing.db"
    status = catalog_status(db)
    assert status["initialized"] is False
    assert status["schema_version"] is None
    assert status["counts"]["files"] == 0
    assert not db.exists()


def test_classify_separates_ea_dir_stubs_from_images() -> None:
    assert classify_path("Unprocessed Photos/2004/2004-01/img.JPG") == (
        "jpeg",
        "jpeg",
        False,
    )
    assert classify_path("Unprocessed Photos/2004/2004-01/raw.RAF") == (
        "raw",
        "raf",
        False,
    )
    assert classify_path("Unprocessed Photos/2004/2004-01/scan.TIF") == (
        "tiff",
        "tiff",
        False,
    )
    # Synology stubs live under @eaDir and often carry image extensions.
    assert classify_path(
        "Unprocessed Photos/2004/2004-01/@eaDir/img.JPG/SYNOFILE_THUMB_M.jpg"
    ) == ("stub", "stub", True)
    assert classify_path("Unprocessed Photos/2004/2004-01/clip.MOV") == (
        "video",
        "mov",
        False,
    )
    assert classify_path("Unprocessed Photos/2004/2004-01/Thumbs.db") == (
        "other",
        "db",
        False,
    )


def test_unique_natural_key_and_stub_split(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        _insert_file(
            conn,
            relative_path="Unprocessed Photos/2004/2004-01/one.jpg",
            size_bytes=1000,
        )
        _insert_file(
            conn,
            relative_path="Unprocessed Photos/2004/2004-01/two.raf",
            size_bytes=2000,
        )
        _insert_file(
            conn,
            relative_path="Unprocessed Photos/2004/2004-01/@eaDir/one.jpg/SYNOFILE_THUMB_M.jpg",
            size_bytes=50,
        )
        _insert_file(
            conn,
            relative_path="Unprocessed Photos/2004/2004-01/clip.mov",
            size_bytes=5000,
        )
        _insert_file(
            conn,
            relative_path="Unprocessed Photos/2004/2004-01/Thumbs.db",
            size_bytes=10,
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            _insert_file(
                conn,
                relative_path="Unprocessed Photos/2004/2004-01/one.jpg",
                size_bytes=999,
            )

        # Same relative path under another share is a different file.
        _insert_file(
            conn,
            source="Photo Archive",
            relative_path="Unprocessed Photos/2004/2004-01/one.jpg",
            size_bytes=300,
        )
        conn.commit()
    finally:
        conn.close()

    status = catalog_status(db)
    counts = status["counts"]
    assert counts["files"] == 6
    assert counts["images"] == 3
    assert counts["videos"] == 1
    assert counts["stubs"] == 1
    assert counts["other"] == 1

    stats = catalog_stats(db)
    assert stats["totals"]["images"] == 3
    assert stats["totals"]["videos"] == 1
    assert stats["totals"]["stubs"] == 1
    assert stats["totals"]["bytes"] == 3300
    assert stats["totals"]["video_bytes"] == 5000
    assert stats["totals"]["files"] == 6

    family = catalog_stats(db, source="Family Photos")
    assert family["totals"]["images"] == 2
    assert family["totals"]["videos"] == 1
    assert family["totals"]["stubs"] == 1
    assert family["totals"]["bytes"] == 3000

    y2004 = catalog_stats(db, year=2004)
    assert y2004["totals"]["images"] == 3
    assert y2004["totals"]["videos"] == 1
    assert y2004["by_year"][0]["folder_year"] == 2004
    assert y2004["by_year"][0]["stubs"] == 1


def test_scan_run_stores_real_and_stub_counts_separately(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            """
            INSERT INTO scan_runs (
                source, root_path, started_at, finished_at, status,
                files_seen, images, videos, stubs, other_files, dirs_seen,
                total_bytes, video_bytes, stub_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "Family Photos",
                "/volume1/Family Photos/Unprocessed Photos/2004/2004-01",
                "2026-12-17T21:00:00Z",
                "2026-12-17T21:00:01Z",
                "completed",
                132,
                65,
                0,
                67,
                0,
                1,
                68_000_000,
                0,
                1_000_000,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    status = catalog_status(db)
    last = status["last_scan"]
    assert last is not None
    assert last["files_seen"] == 132
    assert last["images"] == 65
    assert last["stubs"] == 67
    assert last["status"] == "completed"


def test_corrected_month_day_index_and_dates_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            """
            INSERT INTO files (
                source, relative_path, frame_class, container,
                filename_dt, filename_dt_raw, exif_dt, exif_dt_raw,
                corrected_dt, corrected_source, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "Family Photos",
                "Unprocessed Photos/2004/2004-01/a.jpg",
                "jpeg",
                "jpeg",
                "2004-01-02T07:44:45",
                "2004:01:02 07:44:45",
                "2004-01-02T07:44:45",
                "2004:01:02 07:44:45",
                "2004-01-02 07:44:45",
                "exif",
                0.95,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT filename_dt_raw, exif_dt_raw FROM files WHERE substr(corrected_dt, 6, 5) = ?",
            ("01-02",),
        ).fetchone()
        assert row == ("2004:01:02 07:44:45", "2004:01:02 07:44:45")

        plan = " ".join(
            str(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM files WHERE substr(corrected_dt, 6, 5) = '01-02'"
            )
        )
        assert "idx_files_corrected_month_day" in plan
    finally:
        conn.close()


def test_config_catalog_path_round_trips(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    assert load_config(cfg_path) is None

    custom = UserConfig(catalog_path=str(tmp_path / "my.db"))
    save_config(custom, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded is not None
    assert loaded.catalog_path == str(tmp_path / "my.db")

    # Old config files without catalog_path fall back to the default.
    cfg_path.write_text("creator: Test\n", encoding="utf-8")
    legacy = load_config(cfg_path)
    assert legacy is not None
    assert legacy.catalog_path == str(DEFAULT_CATALOG)
