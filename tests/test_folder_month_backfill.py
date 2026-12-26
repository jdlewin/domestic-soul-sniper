"""GSD-336: NAS-scanned folders get their folder month, and the filter finds them.

The library month filter reads ``folder_year_month``.  Rows scanned from the
NAS had that column NULL while ``folder`` held the right path (``2020/03``),
so month 2020-03 returned nothing.  Two fixes are covered here: the folder
date reader now understands ``2020/03`` (and still understands ``2004/2004-01``),
and the schema v6 step fills the empty columns from the folder path.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import web
from domestic_soul_sniper.catalog import (
    MIGRATIONS,
    SCHEMA_VERSION,
    catalog_library,
    catalog_months,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import build_file_record, parse_folder_dt

SOURCE = "Photos"
NAS_REL = "2020/03/DSCF4614.RAF"
NAS_JPG_REL = "2020/03/DSCF4615.JPG"
LOCAL_REL = "2021/2021-09/2021-09-19T12-00-00_a.jpg"
TOMMY_REL = "tommy/IMG_0001.CR2"
DRAGON_REL = "1969/0001-12-iron_dragon/scan.jpg"


def test_parse_folder_dt_reads_year_slash_month() -> None:
    folder = parse_folder_dt(NAS_REL)
    assert folder["folder_year"] == 2020
    assert folder["folder_month"] == 3
    assert folder["folder_year_month"] == "2020-03"
    assert folder["folder_dt"] == "2020-03-01"
    assert folder["folder_dt_raw"] == "2020/03"

    # The old YYYY-MM shape still parses, and still wins when both appear.
    local = parse_folder_dt(LOCAL_REL)
    assert local["folder_year_month"] == "2021-09"
    assert parse_folder_dt("2004/2004-01/img.jpg")["folder_dt_raw"] == "2004/2004-01"

    # A bare month only counts right after the year segment.
    assert parse_folder_dt("2020/raw/03/img.jpg")["folder_year_month"] is None
    assert parse_folder_dt("2020/12/img.jpg")["folder_year_month"] == "2020-12"
    assert parse_folder_dt("2020/24/img.jpg")["folder_year_month"] is None


def test_parse_folder_dt_keeps_undated_folders_null() -> None:
    for rel in (TOMMY_REL, DRAGON_REL, "2020/img.jpg", "notes.txt"):
        folder = parse_folder_dt(rel)
        assert folder["folder_month"] is None, rel
        assert folder["folder_year_month"] is None, rel
    # A year with no month still records the year, as before.
    assert parse_folder_dt("2017/no-month/img.jpg")["folder_year"] == 2017
    assert parse_folder_dt(TOMMY_REL)["folder_year"] is None


def test_nas_row_builder_writes_folder_month() -> None:
    """The remote scan imports rows through the same builder as the local scan."""
    record = build_file_record(NAS_REL, 900_000, 1.0)
    assert record.folder == "2020/03"
    assert record.folder_year == 2020
    assert record.folder_month == 3
    assert record.folder_year_month == "2020-03"

    local = build_file_record(LOCAL_REL, 900_000, 1.0)
    assert local.folder_year_month == "2021-09"

    tommy = build_file_record(TOMMY_REL, 900_000, 1.0)
    assert tommy.folder_month is None
    assert tommy.folder_year_month is None


def _v5_catalog_with_mixed_rows(tmp_path: Path) -> Path:
    """A schema version 5 catalog: NAS rows with empty month columns, plus locals."""
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    for target in (1, 2, 3, 4, 5):
        conn.executescript(MIGRATIONS[target])
    conn.execute("PRAGMA user_version = 5")
    rows = [
        # NAS-shaped rows: the folder says 2020/03, the columns say nothing.
        (NAS_REL, "2020/03", "DSCF4614.RAF", "raf", "raw", None, None, None, None),
        (NAS_JPG_REL, "2020/03", "DSCF4615.JPG", "jpg", "jpeg", None, None, None, None),
        # A local-scan row: already filled by the scanner, must stay untouched.
        (
            LOCAL_REL,
            "2021/2021-09",
            "2021-09-19T12-00-00_a.jpg",
            "jpg",
            "jpeg",
            2021,
            9,
            "2021-09",
            "2021-09-01",
        ),
        # No month pattern in the folder: stays NULL on purpose.
        (TOMMY_REL, "tommy", "IMG_0001.CR2", "cr2", "raw", None, None, None, None),
        (
            DRAGON_REL,
            "1969/0001-12-iron_dragon",
            "scan.jpg",
            "jpg",
            "jpeg",
            None,
            None,
            None,
            None,
        ),
    ]
    for rel, folder, name, ext, frame_class, year, month, ym, folder_dt in rows:
        conn.execute(
            """
            INSERT INTO files (
                source, relative_path, folder, filename, extension, container,
                frame_class, is_stub, size_bytes, folder_year, folder_month,
                folder_year_month, folder_dt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 900000, ?, ?, ?, ?)
            """,
            (SOURCE, rel, folder, name, ext, ext, frame_class, year, month, ym, folder_dt),
        )
    conn.commit()
    conn.close()
    return db


def _columns(db: Path, rel: str) -> sqlite3.Row:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT folder_year, folder_month, folder_year_month, folder_dt"
            " FROM files WHERE relative_path = ?",
            (rel,),
        ).fetchone()
    finally:
        conn.close()


def test_init_backfills_nas_rows_and_month_filter_hits(tmp_path: Path) -> None:
    db = _v5_catalog_with_mixed_rows(tmp_path)

    result = init_catalog(db)
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["previous_version"] == 5
    assert result["folder_dates_filled"] == 2

    for rel in (NAS_REL, NAS_JPG_REL):
        row = _columns(db, rel)
        assert row["folder_year"] == 2020
        assert row["folder_month"] == 3
        assert row["folder_year_month"] == "2020-03"
        # The backfill fills the month columns only; the scanned folder_dt stays.
        assert row["folder_dt"] is None

    # Local-scan row unchanged.
    local = _columns(db, LOCAL_REL)
    assert (local["folder_year"], local["folder_month"], local["folder_year_month"]) == (
        2021,
        9,
        "2021-09",
    )
    assert local["folder_dt"] == "2021-09-01"

    # Folders with no month pattern are left alone.
    for rel in (TOMMY_REL, DRAGON_REL):
        row = _columns(db, rel)
        assert row["folder_year_month"] is None, rel

    after = catalog_library(db, month="2020-03")
    assert after["total"] == 2
    names = sorted(frame["filename"] for frame in after["frames"])
    assert names == ["DSCF4614.RAF", "DSCF4615.JPG"]
    assert catalog_library(db, month="2021-09")["total"] == 1

    # The months view agrees with the filter now.
    months = {m["folder_month"]: m["files"] for m in catalog_months(db)["months"]}
    assert months["2020-03"] == 2
    assert months["2021-09"] == 1

    # Documented rule: a folder with no month is not reachable by month filter,
    # and stays reachable by filename search.
    assert catalog_library(db, month="2020-03", filename="CR2_")["total"] == 0
    assert catalog_library(db, filename="IMG_0001")["total"] == 1


def test_backfill_runs_twice_without_changing_anything(tmp_path: Path) -> None:
    db = _v5_catalog_with_mixed_rows(tmp_path)
    init_catalog(db)
    snapshot = [_columns(db, rel) for rel in (NAS_REL, LOCAL_REL, DRAGON_REL)]

    again = init_catalog(db)
    assert again["previous_version"] == SCHEMA_VERSION
    assert again["folder_dates_filled"] == 0
    assert [_columns(db, rel) for rel in (NAS_REL, LOCAL_REL, DRAGON_REL)] == snapshot
    assert catalog_library(db, month="2020-03")["total"] == 2


def test_fresh_catalog_needs_no_backfill(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    result = init_catalog(db)
    assert result["created"] is True
    assert result["folder_dates_filled"] == 0


@pytest.mark.parametrize("month", ["2020-13", "2020-03-01", "nope"])
def test_library_month_param_still_rejects_junk(tmp_path: Path, month: str) -> None:
    db = _v5_catalog_with_mixed_rows(tmp_path)
    init_catalog(db)
    with pytest.raises(ValueError):
        catalog_library(db, month=month)


def test_web_library_month_filter_finds_nas_rows(tmp_path: Path) -> None:
    """The owner's repro: GET /api/library?month=2020-03 returned 0 frames."""
    db = _v5_catalog_with_mixed_rows(tmp_path)
    init_catalog(db)
    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="lewinarchives",
        tools={},
    )
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        page = json.loads(
            urllib.request.urlopen(f"{base}/api/library?page=1&month=2020-03").read()
        )
        assert page["total"] == 2
        assert len(page["frames"]) == 2
        names = sorted(frame["filename"] for frame in page["frames"])
        assert names == ["DSCF4614.RAF", "DSCF4615.JPG"]

        unfiltered = json.loads(urllib.request.urlopen(f"{base}/api/library?page=1").read())
        assert unfiltered["total"] == 5
    finally:
        srv.shutdown()
        srv.server_close()
