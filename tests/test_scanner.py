"""Local metadata scanner: exclusions, date parsing, chunk resume, kill/resume."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, scanner
from domestic_soul_sniper.catalog import MIGRATIONS, SCHEMA_VERSION, init_catalog
from domestic_soul_sniper.scanner import (
    ScannerError,
    build_file_record,
    is_excluded,
    parse_filename_dt,
    parse_folder_dt,
    scan_local,
)


def _touch(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_tree(root: Path) -> None:
    _touch(root / "2004/2004-01/2003-03-07T15-48-09-000-IMG.JPG", b"jpeg")
    _touch(root / "2004/2004-01/scan.tif", b"tif")
    _touch(root / "2004/2004-01/@eaDir/scan.jpg/SYNOFILE_THUMB_M.jpg", b"thumb")
    _touch(root / "2004/2004-01/Thumbs.db", b"db")
    _touch(root / "2004/2004-01/.DS_Store", b"ds")
    _touch(root / "2004/2004-01/foo.JPG.@synoresource", b"syno")
    _touch(root / "2004/2004-01/bar.JPG.@synoeastream", b"syno")
    _touch(root / "2004/#recycle/old.jpg", b"old")
    _touch(root / "2004/2004-02/1969-12-31T23-59-59-epoch.jpg", b"epoch")
    _touch(root / "2017/2017-01/clip.MOV", b"mov")
    _touch(root / "2017/2017-01/no-date.jpg", b"jpg")
    _touch(root / "notes.txt", b"note",)
    _touch(root / ".DS_Store", b"ds")


def _rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM files ORDER BY relative_path"))
    finally:
        conn.close()


def test_exclusion_predicate_covers_all_rules() -> None:
    assert is_excluded("2004/2004-01/@eaDir/scan.jpg/SYNOFILE_THUMB_M.jpg")
    assert is_excluded("2004/#recycle/old.jpg")
    assert is_excluded("2004/2004-01/.DS_Store")
    assert is_excluded("2004/2004-01/Thumbs.db")
    assert is_excluded("2004/2004-01/foo.JPG.@synoresource")
    assert is_excluded("2004/2004-01/bar.JPG.@synoeastream")
    assert not is_excluded("2004/2004-01/scan.tif")
    assert not is_excluded("2004/2004-01/@recycle-notes.txt")


def test_parse_filename_dt_patterns() -> None:
    assert parse_filename_dt("2003-03-07T15-48-09-000-IMG.JPG") == (
        "2003-03-07T15:48:09",
        "2003-03-07T15-48-09",
    )
    assert parse_filename_dt("IMG_2003-03-07_15-48-09.jpg") == (
        "2003-03-07T15:48:09",
        "2003-03-07_15-48-09",
    )
    assert parse_filename_dt("2003-03-07.jpg") == ("2003-03-07T00:00:00", "2003-03-07")
    assert parse_filename_dt("IMG_1234.JPG") is None
    assert parse_filename_dt("2003-13-45T15-48-09.jpg") is None


def test_parse_folder_dt_from_year_and_month_segments() -> None:
    folder = parse_folder_dt("Unprocessed Photos/2004/2004-01/img.jpg")
    assert folder["folder_year"] == 2004
    assert folder["folder_month"] == 1
    assert folder["folder_year_month"] == "2004-01"
    assert folder["folder_dt"] == "2004-01-01"
    assert folder["folder_dt_raw"] == "2004/2004-01"

    year_only = parse_folder_dt("Unprocessed Photos/2017/img.jpg")
    assert year_only["folder_year"] == 2017
    assert year_only["folder_month"] is None
    assert year_only["folder_dt"] is None


def test_build_file_record_sets_source_and_confidence() -> None:
    named = build_file_record("2004/2004-01/2003-03-07T15-48-09-000-IMG.JPG", 10, 1.0)
    assert named.filename_dt == "2003-03-07T15:48:09"
    assert named.filename_dt_raw == "2003-03-07T15-48-09"
    assert named.corrected_dt == "2003-03-07T15:48:09"
    assert named.corrected_source == "filename"
    assert named.confidence == scanner.CONFIDENCE_HIGH
    assert named.date_confidence_label == "high"
    assert named.folder_year_month == "2004-01"

    epoch = build_file_record("2004/2004-02/1969-12-31T23-59-59-epoch.jpg", 10, 1.0)
    assert epoch.corrected_source == "filename"
    assert epoch.confidence == scanner.CONFIDENCE_LOW
    assert epoch.date_confidence_label == "low"

    folder_only = build_file_record("2004/2004-01/scan.tif", 10, 1.0)
    assert folder_only.filename_dt is None
    assert folder_only.corrected_dt == "2004-01-01T00:00:00"
    assert folder_only.corrected_source == "folder"
    assert folder_only.confidence == scanner.CONFIDENCE_MEDIUM
    assert folder_only.date_confidence_label == "medium"

    undated = build_file_record("2017/no-month/no-date.jpg", 10, 1.0)
    assert undated.corrected_dt is None
    assert undated.corrected_source is None
    assert undated.confidence is None
    assert undated.date_confidence_label is None


def test_scan_matches_find_minus_exclusions(tmp_path: Path) -> None:
    root = tmp_path / "Photos"
    db = tmp_path / "catalog.db"
    _make_tree(root)

    result = scan_local(root, db)

    assert result["status"] == "completed"
    assert result["source"] == "Photos"
    assert result["chunks_completed"] == 3
    assert result["chunks_skipped"] == 0
    assert [c["chunk_path"] for c in result["chunks"]] == ["2004", "2017", "."]
    assert [c["status"] for c in result["chunks"]] == ["completed"] * 3

    rows = _rows(db)
    scanned = {row["relative_path"] for row in rows}
    find = subprocess.run(
        [
            "find",
            str(root),
            "-type",
            "f",
            "-not",
            "-path",
            "*/@eaDir/*",
            "-not",
            "-path",
            "*/#recycle/*",
            "-not",
            "-name",
            ".DS_Store",
            "-not",
            "-name",
            "Thumbs.db",
            "-not",
            "-name",
            "*.@synoresource",
            "-not",
            "-name",
            "*.@synoeastream",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    expected = {Path(line).relative_to(root).as_posix() for line in find if line}
    assert scanned == expected
    assert len(scanned) == 6

    by_path = {row["relative_path"]: row for row in rows}
    assert by_path["notes.txt"]["frame_class"] == "other"
    assert by_path["2017/2017-01/clip.MOV"]["frame_class"] == "video"
    assert by_path["2004/2004-01/scan.tif"]["corrected_source"] == "folder"
    assert by_path["2004/2004-02/1969-12-31T23-59-59-epoch.jpg"]["confidence"] == 0.1
    assert (
        by_path["2004/2004-01/2003-03-07T15-48-09-000-IMG.JPG"]["relative_path"]
        == "2004/2004-01/2003-03-07T15-48-09-000-IMG.JPG"
    )

    totals = result["totals"]
    assert totals["files_seen"] == 6
    assert totals["images"] == 4
    assert totals["videos"] == 1
    assert totals["other_files"] == 1
    assert totals["stubs"] == 0

    conn = sqlite3.connect(db)
    try:
        run = conn.execute(
            "SELECT * FROM scan_runs WHERE id = ?", (result["scan_run_id"],)
        ).fetchone()
        assert run[0] is not None
        status = conn.execute(
            "SELECT status, files_seen, images, videos, other_files FROM scan_runs WHERE id = ?",
            (result["scan_run_id"],),
        ).fetchone()
        assert status == ("completed", 6, 4, 1, 1)
        chunk_rows = conn.execute(
            "SELECT chunk_path, status, files_seen FROM scan_chunks ORDER BY chunk_path"
        ).fetchall()
        assert [(c[0], c[1]) for c in chunk_rows] == [
            (".", "completed"),
            ("2004", "completed"),
            ("2017", "completed"),
        ]
    finally:
        conn.close()


def test_kill_resume_skips_completed_chunks_and_never_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Photos"
    db = tmp_path / "catalog.db"
    _make_tree(root)

    original = scanner._walk_chunk

    def flaky(root_path: Path, chunk_path: str, counters: dict[str, int]):
        if chunk_path != "2017":
            yield from original(root_path, chunk_path, counters)
            return
        gen = original(root_path, chunk_path, counters)
        yield next(gen)  # one row written inside the chunk transaction
        raise RuntimeError("simulated sleep/kill")

    monkeypatch.setattr(scanner, "_walk_chunk", flaky)
    with pytest.raises(ScannerError):
        scan_local(root, db)

    conn = sqlite3.connect(db)
    try:
        statuses = conn.execute(
            "SELECT chunk_path, status FROM scan_chunks ORDER BY chunk_path"
        ).fetchall()
        assert statuses == [("2004", "completed"), ("2017", "failed")]
        paths = [r[0] for r in conn.execute("SELECT relative_path FROM files")]
        assert all(not p.startswith("2017/") for p in paths)  # rolled back
        assert len(paths) == 3
        run = conn.execute(
            "SELECT status, error FROM scan_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert run[0] == "failed"
        assert "2017" in run[1]
    finally:
        conn.close()

    monkeypatch.setattr(scanner, "_walk_chunk", original)
    resumed = scan_local(root, db)

    assert resumed["status"] == "completed"
    assert resumed["chunks_skipped"] == 1
    assert resumed["chunks_completed"] == 2
    assert [c["status"] for c in resumed["chunks"]] == ["skipped", "completed", "completed"]

    rows = _rows(db)
    paths = [row["relative_path"] for row in rows]
    assert len(paths) == len(set(paths)) == 6
    assert sum(1 for p in paths if p.startswith("2017/")) == 2
    assert resumed["totals"]["files_seen"] == 3  # 2004 chunk was skipped

    conn = sqlite3.connect(db)
    try:
        runs = conn.execute("SELECT id, status FROM scan_runs ORDER BY id").fetchall()
        assert runs[0][1] == "failed"  # chunk error recorded on the run
        assert runs[-1][1] == "completed"
    finally:
        conn.close()


def test_stale_running_scan_run_is_closed_out_on_resume(tmp_path: Path) -> None:
    root = tmp_path / "Photos"
    db = tmp_path / "catalog.db"
    _make_tree(root)
    scan_local(root, db, source="Clean Run")
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO scan_runs (source, root_path, started_at, status) "
            "VALUES ('Photos', ?, '2026-12-17T00:00:00Z', 'running')",
            (str(root),),
        )
        conn.execute(
            "UPDATE scan_chunks SET status = 'failed' WHERE source = 'Clean Run'"
        )
        conn.commit()
    finally:
        conn.close()

    scan_local(root, db, source="Photos")

    conn = sqlite3.connect(db)
    try:
        ghost = conn.execute(
            "SELECT status, error FROM scan_runs WHERE source = 'Photos' AND started_at = '2026-12-17T00:00:00Z'"
        ).fetchone()
        assert ghost == ("cancelled", "interrupted before finish")
    finally:
        conn.close()


def test_rerun_is_up_to_date_and_keeps_user_corrections(tmp_path: Path) -> None:
    root = tmp_path / "Photos"
    db = tmp_path / "catalog.db"
    _make_tree(root)
    scan_local(root, db)

    again = scan_local(root, db)
    assert again["status"] == "up_to_date"
    assert again["scan_run_id"] is None
    assert again["chunks_skipped"] == 3
    assert again["chunks_completed"] == 0

    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE files SET corrected_dt = '1999-05-04T00:00:00', "
            "corrected_source = 'user-frame', confidence = 1.0, "
            "date_confidence_label = 'high' WHERE relative_path = ?",
            ("2004/2004-01/scan.tif",),
        )
        conn.execute(
            "UPDATE scan_chunks SET status = 'failed' WHERE source = 'Photos' AND chunk_path = '2004'"
        )
        conn.commit()
    finally:
        conn.close()

    rescanned = scan_local(root, db)
    assert rescanned["chunks_completed"] == 1
    rows = _rows(db)
    assert len(rows) == 6
    manual = next(r for r in rows if r["relative_path"] == "2004/2004-01/scan.tif")
    assert manual["corrected_dt"] == "1999-05-04T00:00:00"
    assert manual["corrected_source"] == "user-frame"
    assert manual["confidence"] == 1.0


def test_schema_v1_database_migrates_to_v2(tmp_path: Path) -> None:
    db = tmp_path / "v1.db"
    conn = sqlite3.connect(db)
    conn.executescript(MIGRATIONS[1])
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO files (source, relative_path, frame_class) VALUES (?, ?, ?)",
        ("Family Photos", "2004/2004-01/old.jpg", "jpeg"),
    )
    conn.commit()
    conn.close()

    result = init_catalog(db)
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["previous_version"] == 1
    assert result["created"] is False

    conn = sqlite3.connect(db)
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "scan_chunks" in tables
        cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        assert "date_confidence_label" in cols
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        conn.close()


def test_cli_catalog_scan_json_and_human(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "Local Photos"
    db = tmp_path / "catalog.db"
    _make_tree(root)

    assert cli.main(["catalog", "scan", str(root), "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert payload["source"] == "Local Photos"
    assert payload["totals"]["files_seen"] == 6

    # A different --source-id is a separate natural-key namespace, so the CLI
    # scans the same tree under that name.
    assert (
        cli.main(
            [
                "catalog",
                "scan",
                str(root),
                "--source-id",
                "Family Photos",
                "--db",
                str(db),
            ]
        )
        == 0
    )
    human = capsys.readouterr().out
    assert "scan:     Family Photos completed run=" in human
    assert "chunk 2004: files=3" in human
    assert "total: files=6 images=4 videos=1 stubs=0 other=1" in human
