"""GSD-294: catalog months aggregates and files drill-down."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import cli
from domestic_soul_sniper.catalog import (
    CatalogError,
    catalog_files,
    catalog_months,
    connect,
    init_catalog,
)


def _insert(conn, source, relative_path, folder, ext, frame_class, size, corrected=None, *, stub=0):
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    year = None
    month = None
    ym = None
    if folder:
        tail = folder.replace("\\", "/").rsplit("/", 1)
        head = tail[0].split("/")[0]
        if head.isdigit():
            year = int(head)
        if len(tail) == 2 and tail[1].isdigit() and 1 <= int(tail[1]) <= 12:
            month = int(tail[1])
            ym = f"{year:04d}-{month:02d}"
    conn.execute(
        """
        INSERT INTO files (source, relative_path, folder, filename, extension, container,
            frame_class, is_stub, size_bytes, folder_year, folder_month, folder_year_month,
            corrected_dt, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            relative_path,
            folder,
            Path(relative_path).name,
            ext,
            ext,
            frame_class,
            stub,
            size,
            year,
            month,
            ym,
            corrected,
            now,
            now,
        ),
    )


@pytest.fixture()
def catalog_db(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = connect(db)
    try:
        # 2003-03: small, jpg only, capture known for all
        _insert(conn, "Unprocessed", "2003/2003-03/a.jpg", "2003/2003-03", "jpg", "jpeg", 100_000, "2003-03-07T00:00:00")
        _insert(conn, "Unprocessed", "2003/2003-03/b.jpg", "2003/2003-03", "jpg", "jpeg", 200_000, "2003-03-08T00:00:00")
        _insert(conn, "Unprocessed", "2003/2003-03/c.jpg", "2003/2003-03", "jpg", "jpeg", 300_000, "2003-03-09T00:00:00")
        # 2020-03: big, mixed formats, one file with an unknown capture date
        _insert(conn, "Unprocessed", "2020/03/r1.raf", "2020/03", "RAF", "raw", 4_000_000_000, "2020-03-02T00:00:00")
        _insert(conn, "Unprocessed", "2020/03/r2.raf", "2020/03", "RAF", "raw", 3_000_000_000, "2019-12-31T00:00:00")
        _insert(conn, "Unprocessed", "2020/03/h1.heic", "2020/03", "heic", "heic", 500_000_000, None)
        _insert(conn, "Unprocessed", "2020/03/v1.mov", "2020/03", "mov", "video", 1_000_000_000, "2020-03-05T00:00:00")
        _insert(conn, "Unprocessed", "2020/03/stub.jpg", "2020/03", "jpg", "stub", 1_000, None, stub=1)
        # 2021-07 sits in another source and has fewer files than 2003-03
        _insert(conn, "Photo Archive", "2021/2021-07/x.png", "2021/2021-07", "png", "png", 50_000, "2021-07-04T00:00:00")
        conn.commit()
    finally:
        conn.close()
    return db


def test_months_rows_counts_and_formats(catalog_db: Path) -> None:
    payload = catalog_months(catalog_db)

    assert payload["initialized"] is True
    rows = {m["folder_month"]: m for m in payload["months"]}
    assert set(rows) == {"2003-03", "2020-03", "2021-07"}

    big = rows["2020-03"]
    assert big["files"] == 5
    assert big["images"] == 3  # video + stub are not images
    assert big["bytes"] == 8_500_001_000
    assert big["by_format"] == {"raf": 2, "heic": 1, "mov": 1, "jpg": 1}
    assert rows["2003-03"]["by_format"] == {"jpg": 3}
    assert payload["totals"]["months"] == 3
    assert payload["totals"]["files"] == 9


def test_months_keeps_folder_month_and_capture_month_separate(catalog_db: Path) -> None:
    rows = {m["folder_month"]: m for m in catalog_months(catalog_db)["months"]}
    big = rows["2020-03"]

    assert big["folder"] == "2020/03"
    assert big["capture_month_min"] == "2019-12"
    assert big["capture_month_max"] == "2020-03"
    assert big["capture_known_files"] == 3
    assert big["capture_unknown_files"] == 2
    # the folder month never moves because of a corrected capture date
    assert big["folder_month"] == "2020-03"


def test_months_sort_orders(catalog_db: Path) -> None:
    by_bytes = [m["folder_month"] for m in catalog_months(catalog_db, sort="bytes")["months"]]
    by_count = [m["folder_month"] for m in catalog_months(catalog_db, sort="count")["months"]]
    by_files = [m["folder_month"] for m in catalog_months(catalog_db, sort="files")["months"]]

    assert by_bytes == ["2020-03", "2003-03", "2021-07"]
    # 2020-03 and 2003-03 both hold 3 images; ties break on folder-month order
    assert by_count == ["2003-03", "2020-03", "2021-07"]
    assert by_files == ["2020-03", "2003-03", "2021-07"]

    # small source where count and bytes disagree
    filtered = catalog_months(catalog_db, source="Unprocessed", sort="files")["months"]
    assert [m["folder_month"] for m in filtered] == ["2020-03", "2003-03"]


def test_months_sort_rejects_unknown_key(catalog_db: Path) -> None:
    with pytest.raises(CatalogError):
        catalog_months(catalog_db, sort="date")


def test_months_uninitialized_returns_empty(tmp_path: Path) -> None:
    payload = catalog_months(tmp_path / "missing.db")
    assert payload["initialized"] is False
    assert payload["months"] == []


def test_files_by_folder_month_sorted_by_size(catalog_db: Path) -> None:
    payload = catalog_files(catalog_db, month="2020-03", sort="size", limit=3)

    assert payload["total_matching"] == 5
    assert [f["filename"] for f in payload["files"]] == ["r1.raf", "r2.raf", "v1.mov"]
    assert payload["files"][0]["size_bytes"] == 4_000_000_000
    assert payload["files"][0]["folder_month"] == "2020-03"


def test_files_sort_by_date_puts_undated_last(catalog_db: Path) -> None:
    rows = catalog_files(catalog_db, month="2020-03", sort="date", limit=10)["files"]
    dates = [f["corrected_dt"] for f in rows]
    assert dates[0] == "2019-12-31T00:00:00"
    assert dates[-1] is None


def test_files_limit_and_capture_month_filter(catalog_db: Path) -> None:
    limited = catalog_files(catalog_db, month="2003-03", limit=2)
    assert len(limited["files"]) == 2
    assert limited["total_matching"] == 3

    by_capture = catalog_files(catalog_db, capture_month="2019-12")
    assert [f["filename"] for f in by_capture["files"]] == ["r2.raf"]
    # capture-month filter crosses folder-month boundaries
    assert by_capture["files"][0]["folder_month"] == "2020-03"


def test_files_no_month_lists_everything(catalog_db: Path) -> None:
    payload = catalog_files(catalog_db, limit=100)
    assert payload["total_matching"] == 9
    assert len(payload["files"]) == 9


def test_cli_months_json_csv_human(catalog_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["catalog", "months", "--db", str(catalog_db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sort"] == "bytes"
    assert payload["months"][0]["folder_month"] == "2020-03"

    assert cli.main(["catalog", "months", "--db", str(catalog_db), "--csv"]) == 0
    csv_out = capsys.readouterr().out
    header = csv_out.splitlines()[0]
    assert "folder_month,folder,source,files,images,bytes,gb" in header
    assert "capture_month_min,capture_month_max" in header
    assert "raf=2" in csv_out

    assert cli.main(["catalog", "months", "--db", str(catalog_db)]) == 0
    table = capsys.readouterr().out
    assert "FOLDER-MONTH" in table
    assert "5.61" not in table  # pilot-scale GB formatting, numbers come from the fixture
    assert "8.50 GB" in table


def test_cli_files_drill_down(catalog_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(
        ["catalog", "files", "--db", str(catalog_db), "--month", "2003-03", "--limit", "2"]
    ) == 0
    out = capsys.readouterr().out
    assert "matching: 3 (showing 2)" in out
    assert "2003/2003-03" in out

    assert cli.main(
        ["catalog", "files", "--db", str(catalog_db), "--month", "2020-03", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["month"] == "2020-03"
    assert payload["files"][0]["filename"] == "r1.raf"
