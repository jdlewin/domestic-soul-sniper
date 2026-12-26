"""GSD-301: date triangulation, uniform offsets, corrected buckets, strip UI."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, web
from domestic_soul_sniper.catalog import (
    _MIGRATION_V1,
    _MIGRATION_V2,
    SCHEMA_VERSION,
    apply_frame_correction,
    apply_uniform_offset,
    catalog_months_by_date,
    catalog_on_this_day,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.dates import resolve_date
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.session import Session, load_session, save_session

SOURCE = "Family Photos"

ROLL_FILES = (
    "2004-01-01T10-00-00_a.jpg",
    "2004-01-02T07-44-45_b.jpg",
    "2004-01-02T07-45-00_c.jpg",
    "2004-01-03T09-00-00_d.jpg",
)

# Wrong EXIF year used by the synthetic roll (2099 instead of 2004).
OFFSET_SECONDS = int(
    (
        datetime(2004, 1, 2, 7, 44, 45) - datetime(2099, 1, 2, 7, 44, 45)
    ).total_seconds()
)


def _build_roll(tmp_path: Path, *, wrong_exif_year: bool = True) -> tuple[Path, Path]:
    root = tmp_path / SOURCE
    month = root / "2004" / "2004-01"
    month.mkdir(parents=True)
    for index, name in enumerate(ROLL_FILES):
        (month / name).write_bytes(b"x" * (1000 + index * 100))
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    if wrong_exif_year:
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE files SET exif_dt = '2099' || substr(filename_dt, 5), "
            "exif_dt_raw = '2099:01:02 07:44:45'"
        )
        conn.commit()
        conn.close()
    return root, db


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _run_cli(args: list[str], capsys: pytest.CaptureFixture[str]) -> dict:
    code = cli.main([*args, "--json"])
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)


def test_wrong_exif_year_fixed_by_one_uniform_offset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, db = _build_roll(tmp_path)
    before = _snapshot(root)

    # Before correction the wrong EXIF year dominates every bucket.
    months_before = catalog_months_by_date(db)
    assert [m["month"] for m in months_before["months"]] == ["2099-01"]
    otd_before = catalog_on_this_day(db, month_day="01-02")
    assert [g["date"] for g in otd_before["groups"]] == ["2099-01-02"]
    assert otd_before["total"] == 2

    result = _run_cli(
        [
            "catalog",
            "correct",
            "--db",
            str(db),
            "--source",
            SOURCE,
            "--month",
            "2004-01",
            "--offset",
            str(OFFSET_SECONDS),
        ],
        capsys,
    )
    assert result["updated"] == 4
    assert result["originals_touched"] is False
    assert result["session"] is None

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT filename, corrected_dt, corrected_source, confidence, "
        "date_confidence_label FROM files ORDER BY filename"
    ).fetchall()
    conn.close()
    assert {r["corrected_source"] for r in rows} == {"user-uniform"}
    assert {r["confidence"] for r in rows} == {1.0}
    assert {r["date_confidence_label"] for r in rows} == {"high"}
    assert {r["corrected_dt"][:10] for r in rows} == {
        "2004-01-01",
        "2004-01-02",
        "2004-01-03",
    }

    # Month aggregates re-bucket onto the corrected year.
    months_after = _run_cli(
        ["catalog", "months-by-date", "--db", str(db), "--source", SOURCE], capsys
    )
    assert months_after["months"] == [
        {"month": "2004-01", "files": 4, "images": 4, "videos": 0, "bytes": 4600}
    ]
    assert months_after["undated"] == 0

    # On This Day groups by corrected date.
    otd = _run_cli(
        ["catalog", "on-this-day", "01-02", "--db", str(db), "--source", SOURCE],
        capsys,
    )
    assert otd["total"] == 2
    assert [g["date"] for g in otd["groups"]] == ["2004-01-02"]
    assert {f["date_source"] for f in otd["groups"][0]["frames"]} == {"user-uniform"}
    assert {f["confidence"] for f in otd["groups"][0]["frames"]} == {1.0}

    # Neighbor strip picks the busiest day of the month and shows all three days.
    strip = _run_cli(
        ["catalog", "strip", "--db", str(db), "--source", SOURCE, "--month", "2004-01"],
        capsys,
    )
    assert strip["selected_day"] == "2004-01-02"
    assert [(d["role"], d["date"], d["count"]) for d in strip["days"]] == [
        ("previous", "2004-01-01", 1),
        ("selected", "2004-01-02", 2),
        ("next", "2004-01-03", 1),
    ]
    assert all(
        frame["user_corrected"] and frame["date_source"] == "user-uniform"
        for day in strip["days"]
        for frame in day["frames"]
    )

    # Originals are untouched: bytes and mtimes identical, no EXIF rewrite.
    assert _snapshot(root) == before


def test_uniform_offset_by_explicit_path_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _root, db = _build_roll(tmp_path)

    def _no_external(*args, **kwargs):
        raise AssertionError("corrections must not spawn external tools")

    monkeypatch.setattr("subprocess.run", _no_external)
    result = apply_uniform_offset(
        db,
        offset_seconds=OFFSET_SECONDS,
        source=SOURCE,
        paths=["2004/2004-01/2004-01-02T07-44-45_b.jpg"],
    )
    assert result["updated"] == 1
    assert result["frames"][0]["relative_path"].endswith("_b.jpg")
    months = catalog_months_by_date(db)
    # Only the b frame moved off the 2099 EXIF year bucket.
    assert months["months"] == [
        {"month": "2004-01", "files": 1, "images": 1, "videos": 0, "bytes": 1100},
        {"month": "2099-01", "files": 3, "images": 3, "videos": 0, "bytes": 3500},
    ]

    # Second offset applied to the same frame composes on corrected_dt.
    again = apply_uniform_offset(
        db,
        offset_seconds=3600,
        source=SOURCE,
        paths=["2004/2004-01/2004-01-02T07-44-45_b.jpg"],
    )
    assert again["frames"][0]["corrected_dt"] == "2004-01-02T08:44:45"

    with pytest.raises(ValueError):
        apply_uniform_offset(db, offset_seconds=3600)
    with pytest.raises(ValueError):
        apply_uniform_offset(db, offset_seconds=0, month="2004-01")


def test_frame_override_and_session_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, db = _build_roll(tmp_path)
    session_dir = tmp_path / "archive" / "2004" / "2004-01-02-roll"
    session = Session(
        name="roll",
        date="2004-01-02",
        path=str(session_dir),
        original_first_dt="2099-01-02T07:44:45",
        corrected_first_dt="2099-01-02T07:44:45",
    )
    session.ensure_dirs()
    save_session(session)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE files SET session_ref = ? WHERE filename = ?",
        (str(session_dir.resolve()), "2004-01-02T07-44-45_b.jpg"),
    )
    conn.commit()
    conn.close()

    # Scope a uniform offset to the session: catalog row + session.yaml mirror.
    uniform = _run_cli(
        [
            "catalog",
            "correct",
            "--db",
            str(db),
            "--session",
            str(session_dir),
            "--offset",
            str(OFFSET_SECONDS),
        ],
        capsys,
    )
    assert uniform["updated"] == 1
    assert uniform["session"]["previous_offset_seconds"] == 0
    assert uniform["session"]["dt_offset_seconds"] == OFFSET_SECONDS
    assert uniform["session"]["corrected_first_dt"] == "2004-01-02T07:44:45"
    reloaded = load_session(session_dir)
    assert reloaded.dt_offset_seconds == OFFSET_SECONDS
    assert reloaded.date_correction_source == "user-uniform"
    assert reloaded.date_correction_confidence == 1.0

    # A second uniform correction adds to the existing dt_offset_seconds.
    second = apply_uniform_offset(
        db, offset_seconds=-3600, session_path=session_dir
    )
    assert second["session"]["previous_offset_seconds"] == OFFSET_SECONDS
    assert second["session"]["dt_offset_seconds"] == OFFSET_SECONDS - 3600
    reloaded = load_session(session_dir)
    assert reloaded.corrected_first_dt == "2004-01-02T06:44:45"

    # Per-frame corrected_dt override stored in catalog and session manifest.
    frame = _run_cli(
        [
            "catalog",
            "correct",
            "--db",
            str(db),
            "--frame",
            "2004/2004-01/2004-01-01T10-00-00_a.jpg",
            "--corrected-dt",
            "2004-01-05 12:30:00",
            "--confidence",
            "0.8",
            "--session",
            str(session_dir),
        ],
        capsys,
    )
    assert frame["frame"]["corrected_source"] == "user-frame"
    assert frame["frame"]["corrected_dt"] == "2004-01-05T12:30:00"
    assert frame["frame"]["confidence"] == 0.8
    assert frame["frame"]["confidence_label"] == "medium"

    reloaded = load_session(session_dir)
    assert reloaded.frame_corrections["2004-01-01T10-00-00_a"] == {
        "corrected_dt": "2004-01-05T12:30:00",
        "source": "user-frame",
        "confidence": 0.8,
        "relative_path": "2004/2004-01/2004-01-01T10-00-00_a.jpg",
    }

    otd = catalog_on_this_day(db, month_day="01-05", source=SOURCE)
    assert otd["total"] == 1
    assert otd["groups"][0]["frames"][0]["date_source"] == "user-frame"
    assert otd["groups"][0]["frames"][0]["confidence"] == 0.8

    # Frame can also be addressed by absolute path; ambiguity needs --source.
    abs_frame = str((root / "2004" / "2004-01" / ROLL_FILES[3]).resolve())
    by_abs = apply_frame_correction(
        db, frame=abs_frame, corrected_dt="2004-01-04 08:00:00", source=SOURCE
    )
    assert by_abs["frame"]["relative_path"].endswith("_d.jpg")
    assert by_abs["frame"]["corrected_dt"] == "2004-01-04T08:00:00"


def test_rescan_preserves_user_corrections(tmp_path: Path) -> None:
    root, db = _build_roll(tmp_path)
    apply_uniform_offset(
        db, offset_seconds=OFFSET_SECONDS, source=SOURCE, month="2004-01"
    )
    apply_frame_correction(
        db,
        frame="2004/2004-01/2004-01-01T10-00-00_a.jpg",
        corrected_dt="2004-01-05 12:30:00",
        source=SOURCE,
    )

    # Force every chunk to be rescanned so the upsert path runs again.
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM scan_chunks")
    conn.commit()
    conn.close()
    scan_local(root, db, source=SOURCE)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = {
        r["filename"]: (r["corrected_dt"], r["corrected_source"], r["confidence"])
        for r in conn.execute("SELECT filename, corrected_dt, corrected_source, confidence FROM files")
    }
    conn.close()
    assert rows["2004-01-01T10-00-00_a.jpg"] == (
        "2004-01-05T12:30:00",
        "user-frame",
        1.0,
    )
    for name in ROLL_FILES[1:]:
        assert rows[name][1] == "user-uniform"
        assert rows[name][0].startswith("2004-01-")
        assert rows[name][2] == 1.0


def test_migration_v2_to_v3_widens_corrected_source(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(_MIGRATION_V1)
    conn.executescript(_MIGRATION_V2)
    conn.execute("PRAGMA user_version = 2")
    conn.execute(
        """
        INSERT INTO files (
            source, relative_path, filename_dt, corrected_dt,
            corrected_source, confidence
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            SOURCE,
            "2004/2004-01/x.jpg",
            "2004-01-02T07:44:45",
            "2004-01-02T07:44:45",
            "manual",
            0.9,
        ),
    )
    conn.commit()
    conn.close()

    result = init_catalog(db)
    assert result["schema_version"] == SCHEMA_VERSION
    assert SCHEMA_VERSION >= 3
    assert result["previous_version"] == 2
    assert result["created"] is False

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT corrected_source, corrected_dt FROM files").fetchone()
    assert row["corrected_source"] == "user-frame"
    assert row["corrected_dt"] == "2004-01-02T07:44:45"
    indexes = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_files_corrected_month_day" in indexes
    assert "idx_files_source_folder" in indexes

    # All five labels are accepted; anything else violates the CHECK.
    for label in ("user-uniform", "user-frame", "exif", "filename", "folder"):
        conn.execute(
            "INSERT INTO files (source, relative_path, corrected_source) VALUES (?, ?, ?)",
            (SOURCE, f"2004/2004-01/{label}.jpg", label),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO files (source, relative_path, corrected_source) VALUES (?, ?, ?)",
            (SOURCE, "2004/2004-01/bogus.jpg", "manual"),
        )
    conn.close()


def test_resolve_date_priority_and_confidence() -> None:
    row = {
        "corrected_dt": "2010-05-05T10:00:00",
        "corrected_source": "user-uniform",
        "exif_dt": "2099-01-02T07:44:45",
        "filename_dt": "2004-01-02T07:44:45",
        "folder_dt": "2004-01-01",
        "confidence": 1.0,
    }
    resolved = resolve_date(row)
    assert (resolved.dt, resolved.source, resolved.confidence, resolved.label) == (
        "2010-05-05T10:00:00",
        "user-uniform",
        1.0,
        "high",
    )

    row["corrected_source"] = "filename"
    resolved = resolve_date(row)
    assert (resolved.dt, resolved.source) == ("2099-01-02T07:44:45", "exif")
    assert resolved.label == "low"  # far-future EXIF year is flagged low

    row["confidence"] = 0.9  # what the scanner stores for a filename date
    row_no_exif = dict(row, exif_dt=None)
    resolved = resolve_date(row_no_exif)
    assert (resolved.dt, resolved.source) == ("2004-01-02T07:44:45", "filename")
    assert resolved.confidence == pytest.approx(0.9)

    row_folder = {"folder_dt": "1969-01-01"}
    resolved = resolve_date(row_folder)
    assert resolved.source == "folder"
    assert resolved.confidence == 0.1
    assert resolved.label == "low"


def test_web_strip_and_rebucketed_endpoints(tmp_path: Path) -> None:
    _, db = _build_roll(tmp_path)
    apply_uniform_offset(
        db, offset_seconds=OFFSET_SECONDS, source=SOURCE, month="2004-01"
    )
    cfg = UserConfig(
        creator="",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={},
        catalog_path=str(db),
    )
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        page = urllib.request.urlopen(f"{base}/strip").read().decode()
        assert "photo date strip" in page
        assert "day-panel" in page
        assert "/api/strip" in page

        months = json.loads(
            urllib.request.urlopen(f"{base}/api/months").read().decode()
        )
        assert months["initialized"] is True
        assert [m["month"] for m in months["months"]] == ["2004-01"]

        otd = json.loads(
            urllib.request.urlopen(
                f"{base}/api/on-this-day?month_day=01-02&source=Family%20Photos"
            ).read().decode()
        )
        assert otd["total"] == 2
        assert [g["date"] for g in otd["groups"]] == ["2004-01-02"]

        strip = json.loads(
            urllib.request.urlopen(
                f"{base}/api/strip?month=2004-01&source=Family%20Photos"
            ).read().decode()
        )
        assert strip["selected_day"] == "2004-01-02"
        assert [d["role"] for d in strip["days"]] == ["previous", "selected", "next"]
        assert [d["date"] for d in strip["days"]] == [
            "2004-01-01",
            "2004-01-02",
            "2004-01-03",
        ]
        assert [d["count"] for d in strip["days"]] == [1, 2, 1]

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/strip?month=not-a-month")
        assert excinfo.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_cli_human_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, db = _build_roll(tmp_path)
    assert cli.main(["catalog", "months-by-date", "--db", str(db)]) == 0
    assert "2099-01" in capsys.readouterr().out

    assert cli.main(["catalog", "strip", "--db", str(db), "--month", "2099-01"]) == 0
    human = capsys.readouterr().out
    assert "selected: 2099-01-02" in human
    assert "previous 2099-01-01" in human
    assert "next 2099-01-03" in human

    assert cli.main(["catalog", "on-this-day", "01-02", "--db", str(db)]) == 0
    assert "2099-01-02" in capsys.readouterr().out

    assert (
        cli.main(
            [
                "catalog",
                "correct",
                "--db",
                str(db),
                "--source",
                SOURCE,
                "--month",
                "2004-01",
                "--offset",
                str(OFFSET_SECONDS),
            ]
        )
        == 0
    )
    correction = capsys.readouterr().out
    assert "updated=4" in correction
    assert "originals: untouched" in correction
