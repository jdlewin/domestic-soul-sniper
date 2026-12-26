"""GSD-320: the web server upgrades an older catalog before serving.

The live catalog was schema version 3 when the cull views arrived (version 4
adds the keep/reject marks).  Starting the page on a v3 file used to fail
every query and drop the connection.  These tests start from a v3 copy.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import web
from domestic_soul_sniper.catalog import (
    MIGRATIONS,
    SCHEMA_VERSION,
    CatalogSchemaError,
    catalog_status,
)
from domestic_soul_sniper.config import UserConfig

SOURCE = "Family Photos"
REL = "2021/2021-09/2021-09-19T12-00-00_a.jpg"


def _v3_catalog(tmp_path: Path) -> Path:
    """A schema version 3 catalog with one real catalog row, as on the NAS box."""
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    for target in (1, 2, 3):
        conn.executescript(MIGRATIONS[target])
    conn.execute("PRAGMA user_version = 3")
    conn.execute(
        """
        INSERT INTO files (
            source, relative_path, folder, filename, extension, container,
            frame_class, is_stub, size_bytes, folder_year, folder_month,
            folder_year_month, folder_dt, folder_dt_raw, filename_dt,
            filename_dt_raw, corrected_dt, corrected_source, confidence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 900000, 2021, 9, '2021-09',
                  '2021-09-19T12:00:00', '2021-09-19T12:00:00',
                  '2021-09-19T12:00:00', '2021-09-19T12:00:00',
                  '2021-09-19T12:00:00', 'user-uniform', 1.0)
        """,
        (SOURCE, REL, "2021/2021-09", Path(REL).name, "jpg", "jpeg", "jpeg"),
    )
    conn.commit()
    conn.close()
    return db


def _cfg(db: Path, tmp_path: Path) -> UserConfig:
    return UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="lewinarchives",
        tools={},
    )


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def _get_json(url: str) -> dict:
    return json.loads(urllib.request.urlopen(url).read())


def _version(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def test_server_start_migrates_v3_catalog_and_serves_cull_views(
    tmp_path: Path,
) -> None:
    db = _v3_catalog(tmp_path)
    assert _version(db) == 3

    srv, base = _serve(_cfg(db, tmp_path))
    try:
        assert _version(db) == SCHEMA_VERSION

        library = _get_json(f"{base}/api/library")
        assert library["total"] == 1
        assert [f["relative_path"] for f in library["frames"]] == [REL]
        assert library["frames"][0]["cull_state"] is None

        months = _get_json(f"{base}/api/months")
        assert [m["month"] for m in months["months"]] == ["2021-09"]

        otd = _get_json(f"{base}/api/on-this-day?month_day=09-19")
        otd_frames = [
            f for year in otd["years"] for f in year.get("frames", [])
        ]
        assert [f["relative_path"] for f in otd_frames] == [REL]

        strip = _get_json(f"{base}/api/strip?day=2021-09-19")
        strip_frames = [
            f for day in strip["days"] for f in day.get("frames", [])
        ]
        assert [f["relative_path"] for f in strip_frames] == [REL]
    finally:
        srv.shutdown()
        srv.server_close()


def test_old_catalog_without_server_start_asks_for_migration(tmp_path: Path) -> None:
    """Before the server starts, an old catalog gets a clear message, not a crash."""
    db = _v3_catalog(tmp_path)
    with pytest.raises(CatalogSchemaError, match="schema version 3"):
        catalog_status(db)
    with pytest.raises(CatalogSchemaError, match="photo catalog init"):
        catalog_status(db)


def test_unusable_catalog_returns_clear_error_not_silence(tmp_path: Path) -> None:
    # A foreign file cannot be migrated; the page should say why.
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()

    srv, base = _serve(_cfg(db, tmp_path))
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/library")
        assert excinfo.value.code == 500
        body = json.loads(excinfo.value.read())
        assert body["ok"] is False
        assert "not a catalog" in body["error"] or "catalog" in body["error"]
    finally:
        srv.shutdown()
        srv.server_close()
