"""Remote (SSH) inventory transport: NAS script, chunk selector, resume, report."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, remote_scan, scanner
from domestic_soul_sniper.catalog import folder_report, format_report_human
from domestic_soul_sniper.remote_scan import (
    NAS_SCAN_PATH,
    RemoteScanError,
    _ssh_command,
    normalize_remote_root,
    scan_remote,
)


def _touch(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_share(root: Path) -> None:
    """A small share that looks like the real NAS layout."""
    _touch(root / "1969/1969-12-scan/1969-12-31-old-001.jpg", b"old1")
    _touch(root / "1969/1969-12-scan/1969-12-31-old-002.tif", b"old2")
    _touch(root / "2004/2004-01/2004-01-05-IMG_0001.CR2", b"cr2")
    _touch(root / "2004/2004-01/2004-01-05-IMG_0001.jpg", b"jpg")
    _touch(root / "2004/2004-01/@eaDir/2004-01-05-IMG_0001.jpg/SYNOFILE_THUMB_M.jpg", b"thumb")
    _touch(root / "2004/2004-01/Thumbs.db", b"db")
    _touch(root / "2004/2004-01/x.jpg.@synoresource", b"syno")
    _touch(root / "2004/#recycle/deleted.jpg", b"rec")
    _touch(root / "2021/2021-07/2021-07-04-clip.MOV", b"mov")
    _touch(root / "2021/2021-07/2021-07-04-shot.jpg", b"shot")
    _touch(root / "2021/2021-08/2021-08-01-shot.jpg", b"shot2")
    _touch(root / "Dad Scans/scan page 1.tif", b"scan")
    _touch(root / "Wallpapers/wall.jpg", b"wall")
    _touch(root / "root-note.txt", b"note")
    _touch(root / ".DS_Store", b"ds")


def _rows(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _tree_snapshot(root: Path) -> list[tuple[str, int, float]]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            stat = path.stat()
            out.append((path.relative_to(root).as_posix(), stat.st_size, stat.st_mtime))
    return out


@pytest.fixture()
def local_transport(monkeypatch):
    """Route the 'ssh' call to a local python3 that runs the real NAS script."""
    calls: list[dict] = []

    def fake(host, remote_root, chunks, *, python="python3"):
        calls.append(
            {"host": host, "root": remote_root, "chunks": list(chunks), "python": python}
        )
        return [sys.executable, str(NAS_SCAN_PATH), remote_root, *chunks]

    monkeypatch.setattr(remote_scan, "_ssh_command", fake)
    return calls


def _scan(root: Path, db: Path, **kwargs):
    kwargs.setdefault("host", "testnas")
    kwargs.setdefault("python", "python3")
    return scan_remote(str(root), db, **kwargs)


def test_ssh_command_quotes_remote_args() -> None:
    cmd = _ssh_command(
        "lewinarchives",
        "/volume1/Family Photos/Unprocessed Photos",
        ["Dad Scans", "2021/2021-07", "."],
    )
    assert cmd[0] == "ssh"
    assert cmd[1:5] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    assert cmd[5] == "-o"
    assert cmd[-2] == "lewinarchives"
    remote = shlex.split(cmd[-1])
    assert remote == [
        "python3",
        "-",
        "/volume1/Family Photos/Unprocessed Photos",
        "Dad Scans",
        "2021/2021-07",
        ".",
    ]


def test_normalize_remote_root_and_rejects_relative() -> None:
    assert normalize_remote_root("/volume1/Photo Archive/tommy/") == "/volume1/Photo Archive/tommy"
    with pytest.raises(RemoteScanError):
        normalize_remote_root("volume1/Photo Archive")


def test_nas_script_lists_chunks_and_walks_metadata_only(tmp_path: Path) -> None:
    share = tmp_path / "share"
    _make_share(share)
    before = _tree_snapshot(share)

    listed = subprocess.run(
        [sys.executable, str(NAS_SCAN_PATH), str(share), "--list"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(listed.stdout.strip())
    assert payload["event"] == "chunks"
    assert payload["chunks"] == [
        "1969",
        "2004",
        "2021",
        "Dad Scans",
        "Wallpapers",
        ".",
    ]

    walked = subprocess.run(
        [sys.executable, str(NAS_SCAN_PATH), str(share), "2004", "Dad Scans"],
        capture_output=True,
        text=True,
        check=True,
    )
    events = [json.loads(line) for line in walked.stdout.splitlines() if line.strip()]
    rows = [event for event in events if "p" in event]
    paths = sorted(row["p"] for row in rows)
    assert paths == [
        "2004/2004-01/2004-01-05-IMG_0001.CR2",
        "2004/2004-01/2004-01-05-IMG_0001.jpg",
        "Dad Scans/scan page 1.tif",
    ]
    assert all(set(row) == {"p", "s", "m"} for row in rows)
    done = [event for event in events if event.get("event") == "chunk_done"]
    assert [event["chunk"] for event in done] == ["2004", "Dad Scans"]
    assert [event["files"] for event in done] == [2, 1]

    # Read-only guarantee: the NAS script wrote nothing to the scanned tree.
    assert _tree_snapshot(share) == before


def test_nas_script_rejects_escaping_chunk(tmp_path: Path) -> None:
    share = tmp_path / "share"
    _make_share(share)
    for bad in ("/etc", "../share", "2004/../2004"):
        proc = subprocess.run(
            [sys.executable, str(NAS_SCAN_PATH), str(share), bad],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, bad


def test_scan_remote_imports_all_chunks_keyed_by_share_root(
    tmp_path: Path, local_transport
) -> None:
    share = tmp_path / "Unprocessed Photos"
    _make_share(share)
    db = tmp_path / "catalog.db"

    result = _scan(share, db)
    assert result["status"] == "completed"
    assert result["source"] == "Unprocessed Photos"
    assert result["root"] == str(share)
    assert result["chunks_completed"] == 6
    assert result["chunks_skipped"] == 0
    assert local_transport[0]["chunks"] == ["--list"]

    paths = [row["relative_path"] for row in _rows(db, "SELECT relative_path FROM files")]
    assert "2021/2021-07/2021-07-04-shot.jpg" in paths
    assert "Dad Scans/scan page 1.tif" in paths
    assert "root-note.txt" in paths
    # Excluded: @eaDir stubs, #recycle, Thumbs.db, .DS_Store, @synoresource.
    assert not any("@eaDir" in path for path in paths)
    assert not any("#recycle" in path for path in paths)
    assert not any(path.endswith(("Thumbs.db", ".DS_Store", "@synoresource")) for path in paths)

    chunk_status = {
        row["chunk_path"]: row["status"]
        for row in _rows(db, "SELECT chunk_path, status FROM scan_chunks")
    }
    assert set(chunk_status) == {"1969", "2004", "2021", "Dad Scans", "Wallpapers", "."}
    assert set(chunk_status.values()) == {"completed"}

    runs = _rows(
        db, "SELECT status, images, videos, stubs, other_files, files_seen FROM scan_runs"
    )
    assert len(runs) == 1
    assert runs[0]["status"] == "completed"
    assert runs[0]["images"] == 8
    assert runs[0]["videos"] == 1
    assert runs[0]["other_files"] == 1
    assert runs[0]["files_seen"] == 10

    again = _scan(share, db)
    assert again["status"] == "up_to_date"
    assert again["chunks_skipped"] == 6
    assert again["scan_run_id"] is None
    assert len(_rows(db, "SELECT id FROM files")) == 10


def test_scan_remote_chunk_selector_then_resume_without_duplicates(
    tmp_path: Path, local_transport
) -> None:
    share = tmp_path / "Unprocessed Photos"
    _make_share(share)
    db = tmp_path / "catalog.db"

    narrow = _scan(share, db, chunks=["2021/2021-07"])
    assert narrow["status"] == "completed"
    assert narrow["chunks_completed"] == 1
    assert local_transport[0]["chunks"] == ["2021/2021-07"]
    paths = [row["relative_path"] for row in _rows(db, "SELECT relative_path FROM files")]
    assert sorted(paths) == [
        "2021/2021-07/2021-07-04-clip.MOV",
        "2021/2021-07/2021-07-04-shot.jpg",
    ]

    repeat = _scan(share, db, chunks=["2021/2021-07"])
    assert repeat["status"] == "up_to_date"

    full = _scan(share, db)
    assert full["status"] == "completed"
    # Top-level 2021 was not completed yet, so it is walked once; rows upsert.
    assert full["chunks_completed"] == 6
    rows = _rows(db, "SELECT relative_path FROM files")
    assert len(rows) == 10
    assert len({row["relative_path"] for row in rows}) == 10


def test_scan_remote_stream_drop_marks_chunk_failed_then_resumes(
    tmp_path: Path, monkeypatch
) -> None:
    share = tmp_path / "share"
    _make_share(share)
    db = tmp_path / "catalog.db"

    broken = tmp_path / "broken_stream.py"
    broken.write_text(
        "import json, sys\n"
        "sys.stdout.write(json.dumps({'event': 'chunks', 'chunks': ['2004']}) + '\\n')\n"
        "sys.stdout.write(json.dumps({'event': 'chunk_start', 'chunk': '2004'}) + '\\n')\n"
        "sys.stdout.write(json.dumps({'p': '2004/2004-01/2004-01-05-IMG_0001.jpg',\n"
        "                             's': 3, 'm': 1000.0}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.exit(255)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        remote_scan,
        "_ssh_command",
        lambda host, root, chunks, *, python="python3": [
            sys.executable,
            str(broken),
            root,
            *chunks,
        ],
    )

    with pytest.raises(RemoteScanError):
        _scan(share, db, chunks=["2004"])

    chunk = _rows(db, "SELECT status, error FROM scan_chunks WHERE chunk_path = '2004'")[0]
    assert chunk["status"] == "failed"
    run = _rows(db, "SELECT status FROM scan_runs")[0]
    assert run["status"] == "failed"
    partial = [row["relative_path"] for row in _rows(db, "SELECT relative_path FROM files")]
    assert partial == ["2004/2004-01/2004-01-05-IMG_0001.jpg"]

    monkeypatch.undo()
    monkeypatch.setattr(
        remote_scan,
        "_ssh_command",
        lambda host, root, chunks, *, python="python3": [
            sys.executable,
            str(NAS_SCAN_PATH),
            root,
            *chunks,
        ],
    )
    resumed = _scan(share, db, chunks=["2004"])
    assert resumed["status"] == "completed"
    assert resumed["chunks_completed"] == 1
    paths = sorted(row["relative_path"] for row in _rows(db, "SELECT relative_path FROM files"))
    assert paths == [
        "2004/2004-01/2004-01-05-IMG_0001.CR2",
        "2004/2004-01/2004-01-05-IMG_0001.jpg",
    ]


def test_scan_remote_keyboard_interrupt_pauses_and_resumes(
    tmp_path: Path, local_transport, monkeypatch
) -> None:
    share = tmp_path / "share"
    _make_share(share)
    db = tmp_path / "catalog.db"

    original = remote_scan.import_file_row
    seen = {"n": 0}

    def interrupt_after_one(*args, **kwargs):
        seen["n"] += 1
        if seen["n"] > 1:
            raise KeyboardInterrupt
        return original(*args, **kwargs)

    monkeypatch.setattr(remote_scan, "import_file_row", interrupt_after_one)
    with pytest.raises(KeyboardInterrupt):
        _scan(share, db, chunks=["2004"])

    chunk = _rows(db, "SELECT status, error FROM scan_chunks WHERE chunk_path = '2004'")[0]
    assert chunk["status"] == "failed"
    assert "interrupted" in chunk["error"]
    run = _rows(db, "SELECT status FROM scan_runs")[0]
    assert run["status"] == "failed"

    monkeypatch.setattr(remote_scan, "import_file_row", original)
    resumed = _scan(share, db, chunks=["2004"])
    assert resumed["status"] == "completed"
    paths = sorted(row["relative_path"] for row in _rows(db, "SELECT relative_path FROM files"))
    assert paths == [
        "2004/2004-01/2004-01-05-IMG_0001.CR2",
        "2004/2004-01/2004-01-05-IMG_0001.jpg",
    ]


def test_scan_remote_rejects_bad_chunks_and_unreadable_chunk(
    tmp_path: Path, local_transport
) -> None:
    share = tmp_path / "share"
    _make_share(share)
    db = tmp_path / "catalog.db"
    with pytest.raises(RemoteScanError):
        _scan(share, db, chunks=["../outside"])
    with pytest.raises(RemoteScanError):
        _scan(share, db, chunks=["/absolute"])

    # Missing chunk path fails loudly instead of reporting a clean empty chunk.
    with pytest.raises(RemoteScanError):
        _scan(share, db, chunks=["does-not-exist"])
    chunk = _rows(db, "SELECT status, error FROM scan_chunks WHERE chunk_path = 'does-not-exist'")
    assert len(chunk) == 1
    assert chunk[0]["status"] == "failed"
    assert "not a directory" in chunk[0]["error"]


def test_folder_report_matches_scanned_chunk(tmp_path: Path, local_transport) -> None:
    share = tmp_path / "Unprocessed Photos"
    _make_share(share)
    db = tmp_path / "catalog.db"
    _scan(share, db)

    report = folder_report(db, source="Unprocessed Photos", chunk="2004")
    totals = report["totals"]
    assert totals["files"] == 2
    assert totals["images"] == 2
    assert totals["all_bytes"] == 6
    assert [entry["extension"] for entry in report["by_format"]] == ["cr2", "jpg"]

    whole = folder_report(db, source="Unprocessed Photos")
    assert whole["totals"]["files"] == 10
    assert whole["totals"]["images"] == 8
    assert whole["totals"]["videos"] == 1
    assert whole["totals"]["other"] == 1
    assert whole["totals"]["all_bytes"] == 38
    assert whole["totals"]["gb"] == round(38 / 1_000_000_000, 3)

    root_only = folder_report(db, source="Unprocessed Photos", chunk=".")
    assert root_only["totals"]["files"] == 1

    text = format_report_human(report)
    assert "scope:    Unprocessed Photos :: 2004" in text
    assert "by format:" in text
    assert "cr2: files=1" in text


def test_cli_scan_remote_and_report(tmp_path: Path, local_transport, capsys) -> None:
    share = tmp_path / "Unprocessed Photos"
    _make_share(share)
    db = tmp_path / "catalog.db"

    code = cli.main(
        [
            "catalog",
            "scan-remote",
            str(share),
            "--db",
            str(db),
            "--host",
            "testnas",
            "--python",
            "python3",
            "--chunk",
            "2021/2021-07",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "source Unprocessed Photos completed" in out
    assert "chunk 2021/2021-07: files=2" in out

    code = cli.main(
        [
            "catalog",
            "report",
            "--db",
            str(db),
            "--source",
            "Unprocessed Photos",
            "--chunk",
            "2021/2021-07",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["totals"]["files"] == 2
    assert payload["totals"]["videos"] == 1
    assert {entry["extension"] for entry in payload["by_format"]} == {"jpg", "mov"}


def test_scan_local_still_shares_chunk_bookkeeping(tmp_path: Path) -> None:
    """The refactored local scanner keeps its own chunk/resume behaviour."""
    root = tmp_path / "Photos"
    _make_share(root)
    db = tmp_path / "catalog.db"
    result = scanner.scan_local(root, db)
    assert result["status"] == "completed"
    assert result["chunks_completed"] == 6
    assert result["totals"]["images"] == 8
    again = scanner.scan_local(root, db)
    assert again["status"] == "up_to_date"
