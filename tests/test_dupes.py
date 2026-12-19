"""GSD-295: exact-duplicate detection (size candidates, sha256, report, keeper).

All files are synthetic and made inside the test (no real photos).  The local
stand-in root drives the same code path the NAS takes; one test also drives the
SSH branch through the shipped ``nas_sync.py`` script on this machine.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, dupes, sync
from domestic_soul_sniper.catalog import classify_path, init_catalog
from domestic_soul_sniper.dupes import (
    KEEPER_RULE,
    DupesError,
    duplicate_report,
    find_candidates,
    hash_candidates,
    keeper_sort_key,
    push_report,
    twin_stem,
)
from domestic_soul_sniper.sync import HASH_SSH_TIMEOUT

SOURCE = "Family Photos"
NAS_ROOT = "/volume1/Family Photos/Unprocessed Photos"


def _insert(
    conn: sqlite3.Connection,
    relative_path: str,
    *,
    size_bytes: int,
    source: str = SOURCE,
    sha256: str | None = None,
    hashed_at: str | None = None,
    session_ref: str | None = None,
) -> None:
    frame_class, container, is_stub = classify_path(relative_path)
    path = Path(relative_path)
    parts = path.parts
    year = next((int(p) for p in parts if len(p) == 4 and p.isdigit()), None)
    folder_name = next(
        (
            p
            for p in parts
            if len(p) == 7 and p[4] == "-" and p[:4].isdigit() and p[5:].isdigit()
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
            folder_year, folder_month, folder_year_month,
            sha256, hashed_at, session_ref
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            sha256,
            hashed_at,
            session_ref,
        ),
    )


def _make_db(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    return db


def _write(root: Path, relative_path: str, data: bytes) -> Path:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _rows(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _tree(root: Path) -> list[tuple[str, int, float, str]]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            stat = path.stat()
            out.append(
                (
                    path.relative_to(root).as_posix(),
                    stat.st_size,
                    stat.st_mtime,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            )
    return out


# ---------------------------------------------------------------------------
# Synthetic share: identical pair, same-size different pair, unique size
# ---------------------------------------------------------------------------


def _seed_synthetic(tmp_path: Path) -> tuple[Path, Path]:
    """Catalog + local share with one exact pair, one different pair, one unique."""
    db = _make_db(tmp_path)
    root = tmp_path / "nas-share"
    files = {
        "2016/2016-12/twin.jpg": b"A" * 100,  # exact copy of 2020 copy
        "2020/03/twin.jpg": b"A" * 100,
        "2016/2016-12/other-a.jpg": b"B" * 120,  # same size, different bytes
        "2020/03/other-b.jpg": b"C" * 120,
        "2016/2016-12/unique.jpg": b"U" * 37,  # unique size, never a candidate
    }
    conn = sqlite3.connect(db)
    try:
        for rel, data in files.items():
            _write(root, rel, data)
            _insert(conn, rel, size_bytes=len(data))
        conn.commit()
    finally:
        conn.close()
    return db, root


def test_candidates_groups_by_size_and_skips_unique_size(tmp_path: Path) -> None:
    db, _ = _seed_synthetic(tmp_path)

    payload = find_candidates(db)

    assert payload["candidate_groups"] == 2
    assert payload["candidate_files"] == 4
    sizes = sorted(group["size_bytes"] for group in payload["groups"])
    assert sizes == [100, 120]
    # unique.jpg (size 37) is not a candidate at all.
    listed = [f["relative_path"] for g in payload["groups"] for f in g["files"]]
    assert "2016/2016-12/unique.jpg" not in listed
    for group in payload["groups"]:
        assert group["copies"] == 2
        assert group["potential_reclaim_bytes"] == group["size_bytes"]
        assert group["all_hashed"] is False


def test_candidates_orders_likely_twins_by_filename(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    conn = sqlite3.connect(db)
    try:
        for rel in (
            "2020/03/frame-b.jpg",
            "2020/03/frame-a-1.jpg",
            "2020/03/frame-a.jpg",
            "2020/03/frame-a-theta.jpg",
        ):
            _insert(conn, rel, size_bytes=500)
        conn.commit()
    finally:
        conn.close()

    assert twin_stem("frame-a-1.jpg") == "frame-a"
    assert twin_stem("frame-a-theta.jpg") == "frame-a"
    assert twin_stem("frame-a.JPG") == "frame-a"

    payload = find_candidates(db)
    group = payload["groups"][0]
    names = [f["filename"] for f in group["files"]]
    assert names == ["frame-a.jpg", "frame-a-1.jpg", "frame-a-theta.jpg", "frame-b.jpg"]


def test_candidates_month_scope_keeps_groups_with_a_file_in_that_month(
    tmp_path: Path,
) -> None:
    db, _ = _seed_synthetic(tmp_path)

    scoped = find_candidates(db, month="2020-03")

    assert scoped["candidate_groups"] == 2
    # 2016-12 has no rows on its own outside the shared groups.
    assert find_candidates(db, month="2021-07")["candidate_groups"] == 0


# ---------------------------------------------------------------------------
# Hash pass (local stand-in root)
# ---------------------------------------------------------------------------


def test_hash_stores_sha256_and_hashed_at(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)

    result = hash_candidates(db, local_root=str(root), python="python3")

    assert result["hashed"] == 4
    assert result["already_hashed"] == 0
    assert result["pending"] == 0
    assert result["transport"]["mode"] == "local"
    assert result["originals_touched"] is False
    rows = _rows(
        db, "SELECT relative_path, sha256, hashed_at FROM files ORDER BY relative_path"
    )
    by_path = {row["relative_path"]: row for row in rows}
    assert (
        by_path["2016/2016-12/twin.jpg"]["sha256"]
        == hashlib.sha256(b"A" * 100).hexdigest()
    )
    assert (
        by_path["2020/03/twin.jpg"]["sha256"]
        == by_path["2016/2016-12/twin.jpg"]["sha256"]
    )
    assert (
        by_path["2016/2016-12/other-a.jpg"]["sha256"]
        != by_path["2020/03/other-b.jpg"]["sha256"]
    )
    assert by_path["2016/2016-12/unique.jpg"]["sha256"] is None  # not a candidate
    for row in rows:
        if row["sha256"]:
            assert row["hashed_at"]


def test_hash_rerun_resumes_and_skips_already_hashed(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)
    first = hash_candidates(db, local_root=str(root), python="python3")
    assert first["hashed"] == 4
    before = {
        row["relative_path"]: (row["sha256"], row["hashed_at"])
        for row in _rows(db, "SELECT relative_path, sha256, hashed_at FROM files")
    }

    second = hash_candidates(db, local_root=str(root), python="python3")

    assert second["hashed"] == 0
    assert second["already_hashed"] == 4
    assert second["pending"] == 0
    assert second["folders"] == []
    after = {
        row["relative_path"]: (row["sha256"], row["hashed_at"])
        for row in _rows(db, "SELECT relative_path, sha256, hashed_at FROM files")
    }
    assert after == before


def test_hash_limit_then_resume(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)

    partial = hash_candidates(db, local_root=str(root), python="python3", limit=2)
    assert partial["hashed"] == 2
    assert partial["pending"] == 2

    rest = hash_candidates(db, local_root=str(root), python="python3")
    assert rest["hashed"] == 2
    assert rest["already_hashed"] == 2
    assert rest["pending"] == 0


def _seed_order_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """Early folder holds a small-saving pair; later folder a bigger 3-copy group."""
    db = _make_db(tmp_path)
    root = tmp_path / "nas-share"
    files = {
        "2019/2019-01/small-a.jpg": b"S" * 11,
        "2019/2019-01/small-b.jpg": b"T" * 11,
        "2021/2021-05/big-a.jpg": b"X" * 10,
        "2021/2021-05/big-b.jpg": b"X" * 10,
        "2021/2021-05/big-c.jpg": b"X" * 10,
    }
    conn = sqlite3.connect(db)
    try:
        for rel, data in files.items():
            _write(root, rel, data)
            _insert(conn, rel, size_bytes=len(data))
        conn.commit()
    finally:
        conn.close()
    return db, root


def test_hash_potential_order_takes_biggest_group_first_and_keeps_it_whole(
    tmp_path: Path,
) -> None:
    db, root = _seed_order_fixture(tmp_path)

    # Potential: 11 x (2-1) = 11 for the early pair; 10 x (3-1) = 20 for the
    # later trio.  The trio wins even though its files are smaller.
    result = hash_candidates(db, local_root=str(root), python="python3", limit=1)

    assert result["order"] == "potential"
    # The limit applies between whole size-groups, never mid-group.
    assert result["hashed"] == 3
    assert result["stopped_at_limit"] is True
    assert result["pending"] == 2
    rows = {
        row["relative_path"]: row["sha256"]
        for row in _rows(db, "SELECT relative_path, sha256 FROM files")
    }
    assert rows["2021/2021-05/big-a.jpg"]
    assert rows["2021/2021-05/big-b.jpg"]
    assert rows["2021/2021-05/big-c.jpg"]
    assert rows["2019/2019-01/small-a.jpg"] is None
    assert rows["2019/2019-01/small-b.jpg"] is None


def test_hash_path_order_keeps_the_old_walk_and_stops_at_limit(
    tmp_path: Path,
) -> None:
    db, root = _seed_order_fixture(tmp_path)

    result = hash_candidates(
        db, local_root=str(root), python="python3", limit=1, order="path"
    )

    assert result["order"] == "path"
    assert result["hashed"] == 1
    rows = {
        row["relative_path"]: row["sha256"]
        for row in _rows(db, "SELECT relative_path, sha256 FROM files")
    }
    assert rows["2019/2019-01/small-a.jpg"]
    assert rows["2019/2019-01/small-b.jpg"] is None
    assert rows["2021/2021-05/big-a.jpg"] is None


def test_hash_rejects_unknown_order(tmp_path: Path) -> None:
    db, root = _seed_order_fixture(tmp_path)

    with pytest.raises(DupesError, match="order"):
        hash_candidates(db, local_root=str(root), python="python3", order="random")


def test_hash_skips_size_mismatch_and_missing_without_hashing(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)
    # The catalog still says 100 bytes for twin.jpg, but the file on disk grew;
    # other-b.jpg is gone from disk.
    _write(root, "2016/2016-12/twin.jpg", b"A" * 101)
    (root / "2020/03/other-b.jpg").unlink()

    result = hash_candidates(db, local_root=str(root), python="python3")

    reasons = {item["relative_path"]: item["reason"] for item in result["skipped"]}
    assert reasons["2016/2016-12/twin.jpg"] == "size mismatch"
    assert reasons["2020/03/other-b.jpg"] == "missing"
    assert result["hashed"] == 2
    rows = {
        row["relative_path"]: row["sha256"]
        for row in _rows(db, "SELECT relative_path, sha256 FROM files")
    }
    assert rows["2016/2016-12/twin.jpg"] is None
    assert rows["2020/03/other-b.jpg"] is None
    assert rows["2020/03/twin.jpg"] is not None
    assert rows["2016/2016-12/other-a.jpg"] is not None


def test_hash_never_modifies_originals(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)
    before = _tree(root)

    hash_candidates(db, local_root=str(root), python="python3")

    assert _tree(root) == before


def test_hash_batches_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, root = _seed_synthetic(tmp_path)
    seen: list[list[str]] = []
    real_hash_target = sync.hash_target

    def counting_hash(target, remote_dir, rels, *, python="python3", timeout=None):
        seen.append(list(rels))
        return real_hash_target(target, remote_dir, rels, python=python)

    monkeypatch.setattr(dupes, "hash_target", counting_hash)

    result = hash_candidates(db, local_root=str(root), python="python3", batch_size=1)

    assert result["hashed"] == 4
    assert [len(batch) for batch in seen] == [1, 1, 1, 1]


def test_hash_month_scope_includes_a_twin_from_another_month(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)

    result = hash_candidates(
        db, month="2020-03", local_root=str(root), python="python3"
    )

    # Both 2020-03 files are candidates only because of their 2016-12 twins.
    assert result["candidate_files"] == 2
    assert result["hashed"] == 2
    rows = {
        row["relative_path"]: row["sha256"]
        for row in _rows(db, "SELECT relative_path, sha256 FROM files")
    }
    assert rows["2020/03/twin.jpg"] is not None
    assert rows["2020/03/other-b.jpg"] is not None
    assert rows["2016/2016-12/twin.jpg"] is None  # other month untouched


def test_hash_requires_known_share_root_without_local_root(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "2020/03/a.jpg", size_bytes=10)
        _insert(conn, "2020/03/b.jpg", size_bytes=10)
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(DupesError, match="no share root known"):
        hash_candidates(db, host="nas-test", python="python3")


# ---------------------------------------------------------------------------
# Report: exact groups, reclaim estimate, rollup per folder-month
# ---------------------------------------------------------------------------


def test_report_groups_only_identical_bytes(tmp_path: Path) -> None:
    db, root = _seed_synthetic(tmp_path)
    hash_candidates(db, local_root=str(root), python="python3")

    report = duplicate_report(db)

    assert report["totals"]["exact_groups"] == 1
    group = report["groups"][0]
    assert group["copies"] == 2
    assert group["size_bytes"] == 100
    assert group["reclaimable_bytes"] == 100  # size x (copies - 1)
    assert group["sha256"] == hashlib.sha256(b"A" * 100).hexdigest()
    paths = {f["relative_path"] for f in group["files"]}
    assert paths == {"2016/2016-12/twin.jpg", "2020/03/twin.jpg"}
    # Same-size, different-byte pair is never an exact group.
    assert all("other" not in p for p in paths)
    totals = report["totals"]
    assert totals["reclaimable_bytes"] == 100
    assert totals["duplicate_copies"] == 1
    assert totals["candidates_hashed"] == 4
    assert totals["candidates_pending"] == 0
    assert report["keeper_rule"] == KEEPER_RULE


def test_report_rolls_reclaimable_up_per_folder_month(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    digest = "a" * 64
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "2016/2016-12/img.jpg", size_bytes=50, sha256=digest)
        _insert(conn, "2020/03/img.jpg", size_bytes=50, sha256=digest)
        _insert(conn, "2021/2021-07/img.jpg", size_bytes=50, sha256=digest)
        conn.commit()
    finally:
        conn.close()

    report = duplicate_report(db)

    group = report["groups"][0]
    assert group["copies"] == 3
    assert group["reclaimable_bytes"] == 100  # 50 x (3 - 1)
    assert group["keeper"]["relative_path"] == "2016/2016-12/img.jpg"
    months = {m["folder_month"]: m for m in report["months"]}
    assert months["2016-12"]["reclaimable_bytes"] == 0
    assert months["2016-12"]["keeper_copies"] == 1
    assert months["2020-03"]["reclaimable_bytes"] == 50
    assert months["2021-07"]["reclaimable_bytes"] == 50
    assert report["totals"]["reclaimable_bytes"] == 100


def test_report_before_hashing_reports_ceiling_only(tmp_path: Path) -> None:
    db, _ = _seed_synthetic(tmp_path)

    report = duplicate_report(db)

    assert report["totals"]["exact_groups"] == 0
    assert report["groups"] == []
    totals = report["totals"]
    assert totals["candidates_hashed"] == 0
    assert totals["candidates_pending"] == 4
    assert totals["potential_reclaim_bytes"] == 220  # 100 + 120, unconfirmed
    assert totals["reclaimable_bytes"] == 0


# ---------------------------------------------------------------------------
# Keeper ranking rule
# ---------------------------------------------------------------------------


def test_keeper_rule_prefers_session_reference_then_earliest_year(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    digest = "b" * 64
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "2016/2016-12/short.jpg", size_bytes=40, sha256=digest)
        _insert(conn, "2020/03/short.jpg", size_bytes=40, sha256=digest)
        _insert(
            conn,
            "2021/2021-07/longer-name.jpg",
            size_bytes=40,
            sha256=digest,
            session_ref="/Users/lawrence/archive/2021-07-04-pilot",
        )
        conn.commit()
    finally:
        conn.close()

    report = duplicate_report(db)
    keeper = report["groups"][0]["keeper"]
    assert keeper["relative_path"] == "2021/2021-07/longer-name.jpg"

    # Without the session reference the earliest year folder wins.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE files SET session_ref = NULL")
    conn.commit()
    conn.close()
    report = duplicate_report(db)
    assert report["groups"][0]["keeper"]["relative_path"] == "2016/2016-12/short.jpg"


def test_keeper_rule_then_shortest_then_alphabetical_path() -> None:
    rows = [
        {
            "session_ref": None,
            "folder_year": 2020,
            "relative_path": "2020/03/bb.jpg",
            "source": "s",
        },
        {
            "session_ref": None,
            "folder_year": 2020,
            "relative_path": "2020/03/aa.jpg",
            "source": "s",
        },
        {
            "session_ref": None,
            "folder_year": 2020,
            "relative_path": "2020/03/longer.jpg",
            "source": "s",
        },
    ]
    ordered = sorted(rows, key=keeper_sort_key)
    # same year: shortest path first, then alphabetical
    assert ordered[0]["relative_path"] == "2020/03/aa.jpg"


# ---------------------------------------------------------------------------
# CLI + control-folder push
# ---------------------------------------------------------------------------


def test_cli_dupes_candidates_hash_report_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db, root = _seed_synthetic(tmp_path)

    assert cli.main(["catalog", "dupes", "candidates", "--db", str(db), "--json"]) == 0
    candidates = json.loads(capsys.readouterr().out)
    assert candidates["candidate_groups"] == 2

    assert (
        cli.main(
            [
                "catalog",
                "dupes",
                "hash",
                "--db",
                str(db),
                "--root",
                str(root),
                "--python",
                "python3",
                "--json",
            ]
        )
        == 0
    )
    hashed = json.loads(capsys.readouterr().out)
    assert hashed["hashed"] == 4
    assert hashed["originals_touched"] is False

    control = tmp_path / "control-dupes"
    assert (
        cli.main(
            [
                "catalog",
                "dupes",
                "report",
                "--db",
                str(db),
                "--push",
                "--root",
                str(control),
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["totals"]["exact_groups"] == 1
    assert report["totals"]["reclaimable_bytes"] == 100
    assert report["pushed"]["remote"] is False
    assert (control / "dupes-report.json").is_file()
    markdown = (control / "dupes-report.md").read_text(encoding="utf-8")
    assert "keeper rule" in markdown.lower()
    assert "Nothing was deleted" in markdown
    assert "| 2020-03 |" in markdown


def test_cli_dupes_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db, root = _seed_synthetic(tmp_path)
    assert cli.main(["catalog", "dupes", "candidates", "--db", str(db)]) == 0
    assert "candidates:" in capsys.readouterr().out
    assert (
        cli.main(["catalog", "dupes", "hash", "--db", str(db), "--root", str(root)])
        == 0
    )
    assert "hashed:" in capsys.readouterr().out
    assert cli.main(["catalog", "dupes", "report", "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "KEEP" in out and "copy" in out


def test_cli_catalog_report_keeps_its_own_formatter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: the dupes formatter must not shadow the catalog report one."""
    missing = tmp_path / "missing.db"
    assert cli.main(["catalog", "report", "--db", str(missing)]) == 0
    assert "report:   not initialized" in capsys.readouterr().out

    db, _ = _seed_synthetic(tmp_path)
    assert cli.main(["catalog", "report", "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("catalog:  ")
    assert "files:" in out
    assert "Exact duplicates" not in out


# ---------------------------------------------------------------------------
# SSH branch, driven through the shipped nas_sync.py on this machine
# ---------------------------------------------------------------------------


def _ssh_stand_in(
    monkeypatch: pytest.MonkeyPatch, nas_root: Path, host: str = "nas-test"
):
    calls: list[list[str]] = []

    def _local(raw: str) -> Path:
        if raw.startswith(NAS_ROOT):
            return nas_root / raw[len(NAS_ROOT) :].lstrip("/")
        return Path(raw)

    def fake_ssh(
        host_: str, command: str, *, check: bool = True, input_text=None, timeout=None
    ):
        calls.append(["ssh", host_, command, str(timeout)])
        parts = shlex.split(command)
        if parts[:2] == ["mkdir", "-p"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if parts[:2] == ["python3", "-"]:
            proc = subprocess.run(
                [sys.executable, "-", str(_local(parts[2])), *parts[3:]],
                input=input_text,
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            proc = subprocess.CompletedProcess(command, 1, "", f"unexpected: {command}")
        if check and proc.returncode != 0:
            raise RuntimeError(f"ssh {host_}: {command} failed: {proc.stderr}")
        return proc

    def fake_rsync(src: str, dest: str, *, extra=()) -> None:
        calls.append(["rsync", src, dest, *extra])
        source = Path(src)
        assert dest.startswith(f"{host}:"), dest
        target = nas_root.parent / "pushed" / Path(dest.split(":", 1)[1]).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    monkeypatch.setattr(sync, "_ssh_run", fake_ssh)
    monkeypatch.setattr(dupes, "_ssh_run", fake_ssh)
    monkeypatch.setattr(dupes, "_rsync", fake_rsync)
    return calls


def test_hash_over_ssh_uses_shipped_nas_sync_script_and_quoted_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    nas_root = tmp_path / "nas-root"
    files = {
        "2016/2016-12/twin.jpg": b"A" * 100,
        "2020/03/twin.jpg": b"A" * 100,
        "2016/2016-12/other.jpg": b"B" * 120,
        "2020/03/other.jpg": b"C" * 120,
    }
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO scan_runs (source, root_path, started_at, status) VALUES (?, ?, ?, ?)",
        (SOURCE, NAS_ROOT, "2026-12-18T00:00:00Z", "completed"),
    )
    try:
        for rel, data in files.items():
            _write(nas_root, rel, data)
            _insert(conn, rel, size_bytes=len(data))
        conn.commit()
    finally:
        conn.close()
    calls = _ssh_stand_in(monkeypatch, nas_root)

    result = hash_candidates(db, host="nas-test", python="python3", batch_size=2)

    assert result["transport"]["mode"] == "ssh"
    assert result["transport"]["root"] == NAS_ROOT
    assert result["hashed"] == 4
    python_calls = [c[2] for c in calls if c[2].startswith("python3 -")]
    assert python_calls
    hash_calls = [c for c in python_calls if "--hash" in c]
    listing_calls = [c for c in python_calls if "--hash" not in c]
    # Biggest potential group first (120 x 1 before 100 x 1); each folder is
    # listed once per run and hashed once for each group it holds a file in.
    assert len(listing_calls) == 2
    assert len(hash_calls) == 4
    # The share root with a space stays one quoted argument (plus the folder).
    assert shlex.split(hash_calls[0])[2] == f"{NAS_ROOT}/2016/2016-12"
    # Hash requests get the longer SSH limit; listing keeps the plain limit.
    hash_timeouts = {c[3] for c in calls if c[0] == "ssh" and "--hash" in c[2]}
    assert hash_timeouts == {str(HASH_SSH_TIMEOUT)}
    assert HASH_SSH_TIMEOUT == 1800

    report = duplicate_report(db)
    assert report["totals"]["exact_groups"] == 1
    assert report["totals"]["reclaimable_bytes"] == 100


def test_hash_timeout_is_passed_through_and_must_be_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, root = _seed_synthetic(tmp_path)
    seen: list[float | None] = []
    real_hash_target = sync.hash_target

    def capture(target, remote_dir, rels, *, python="python3", timeout=None):
        seen.append(timeout)
        return real_hash_target(target, remote_dir, rels, python=python)

    monkeypatch.setattr(dupes, "hash_target", capture)

    hash_candidates(db, local_root=str(root), python="python3", hash_timeout=4200)

    assert seen and set(seen) == {4200}
    with pytest.raises(DupesError, match="hash timeout"):
        hash_candidates(db, local_root=str(root), python="python3", hash_timeout=0)


def test_cli_dupes_hash_accepts_hash_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, _ = _seed_synthetic(tmp_path)
    seen: dict[str, object] = {}

    def fake_hash_candidates(path, **kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(cli, "hash_candidates", fake_hash_candidates)

    assert (
        cli.main(
            [
                "catalog",
                "dupes",
                "hash",
                "--db",
                str(db),
                "--json",
                "--hash-timeout",
                "2400",
            ]
        )
        == 0
    )
    assert seen["hash_timeout"] == 2400
    capsys.readouterr()

    assert cli.main(["catalog", "dupes", "hash", "--db", str(db), "--json"]) == 0
    assert seen["hash_timeout"] == HASH_SSH_TIMEOUT


def test_report_push_over_ssh_writes_control_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_db(tmp_path)
    digest = "c" * 64
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "2016/2016-12/a.jpg", size_bytes=10, sha256=digest)
        _insert(conn, "2020/03/a.jpg", size_bytes=10, sha256=digest)
        conn.commit()
    finally:
        conn.close()
    nas_root = tmp_path / "nas-root"
    nas_root.mkdir(parents=True)
    calls = _ssh_stand_in(monkeypatch, nas_root)

    payload = duplicate_report(db)
    pushed = push_report(payload, host="nas-test")

    assert pushed["remote"] is True
    assert pushed["path"].startswith(
        "nas-test:/volume1/Photo Archive/domestic-soul-sniper/dupes"
    )
    assert any(c[0] == "rsync" for c in calls)
    assert any("domestic-soul-sniper/dupes" in c[2] for c in calls if c[0] == "ssh")
    pushed_files = {p.name for p in (tmp_path / "pushed").iterdir()}
    assert pushed_files == {"dupes-report.json", "dupes-report.md"}
