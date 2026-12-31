"""GSD-346→345 integration: manifests built from the owner's dupe marks."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from domestic_soul_sniper.catalog import init_catalog
from domestic_soul_sniper.dupes import mark_dupe
from domestic_soul_sniper.reclaim import (
    ReclaimError,
    approve_manifest,
    build_manifest_from_marks,
    delete_manifest,
    dry_run_manifest,
    record_delete,
    verify_against_catalog,
    write_manifest,
)

SRC = "Unprocessed Photos"
SET_X = b"clip-x" * 6000
SHA_X = hashlib.sha256(SET_X).hexdigest()
PATHS = [
    "2014/2014-03/keeper.MOV",   # earliest-year auto keeper
    "2015/2015-07/mid.MOV",
    "2019/2019-01/user-keep.MOV",  # the owner's chosen keeper
]


def _env(tmp_path: Path):
    root = tmp_path / "share"
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO scan_runs (source, root_path, started_at, status) VALUES (?,?,?, 'completed')",
        (SRC, str(root), "2026-12-30T00:00:00Z"),
    )
    for rel in PATHS:
        folder = str(Path(rel).parent)
        conn.execute(
            "INSERT INTO files (source, relative_path, filename, folder, folder_year,"
            " folder_month, folder_year_month, size_bytes, frame_class, is_stub, sha256)"
            " VALUES (?,?,?,?,?,?,?,?,'video',0,?)",
            (SRC, rel, Path(rel).name, folder, int(rel[:4]), rel[5:7],
             rel[:4] + "-" + rel[5:7], len(SET_X), SHA_X),
        )
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SET_X)
    conn.commit()
    conn.close()
    return root, db


def test_marks_manifest_respects_owner_keeper_and_survivors(tmp_path: Path) -> None:
    root, db = _env(tmp_path)
    # owner queues the two older copies and explicitly keeps the newest
    mark_dupe(db, source=SRC, relative_path=PATHS[0], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[1], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[2], action="keep")

    m = build_manifest_from_marks(db)
    assert m["mode"] == "from-marks"
    assert [e["relative_path"] for e in m["entries"]] == sorted([PATHS[0], PATHS[1]])
    assert m["entries"][0]["keeper"]["relative_path"] == PATHS[2]
    assert m["totals"]["copies"] == 2 and m["totals"]["groups"] == 1
    assert m["blocked_sets"] == []
    assert m["list_sha256"]


def test_marks_manifest_quarantines_no_survivor_sets(tmp_path: Path) -> None:
    root, db = _env(tmp_path)
    for rel in PATHS:
        mark_dupe(db, source=SRC, relative_path=rel, action="delete")
    with pytest.raises(ReclaimError, match="survivor|blocked"):
        build_manifest_from_marks(db)


def test_marks_dry_run_and_verify(tmp_path: Path) -> None:
    root, db = _env(tmp_path)
    mark_dupe(db, source=SRC, relative_path=PATHS[1], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[2], action="keep")
    m = build_manifest_from_marks(db)

    v = verify_against_catalog(m, db)
    assert v["ok"], v["problems"]

    out = dry_run_manifest(m, db_path=db)
    assert out["ok"] and out["copies"] == 1
    assert out["bytes"] == len(SET_X)

    # owner changes their mind after the manifest: delete stops
    mark_dupe(db, source=SRC, relative_path=PATHS[1], action="clear")
    v2 = verify_against_catalog(m, db)
    assert not v2["ok"]
    assert any("no longer queued" in p for p in v2["problems"])


def test_marks_survivor_queueing_after_manifest_blocks_delete(tmp_path: Path) -> None:
    root, db = _env(tmp_path)
    mark_dupe(db, source=SRC, relative_path=PATHS[1], action="delete")
    m = build_manifest_from_marks(db)
    # queue EVERYTHING after the manifest was built
    mark_dupe(db, source=SRC, relative_path=PATHS[0], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[2], action="delete")
    v = verify_against_catalog(m, db)
    assert not v["ok"]
    assert any("no un-queued survivor" in p for p in v["problems"])


def test_marks_full_local_loop_records_catalog_tombstone(tmp_path: Path) -> None:
    root, db = _env(tmp_path)
    mark_dupe(db, source=SRC, relative_path=PATHS[0], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[2], action="keep")
    m = build_manifest_from_marks(db)
    out_dir = tmp_path / "manifests"
    path = write_manifest(m, out_dir)
    key = tmp_path / "approval.key"
    approved = approve_manifest(path, approver="JD", note="loop", key_path=key, now=1798800000)

    result = delete_manifest(
        approved,
        confirm="DELETE",
        db_path=db,
        local_root=str(root),
        manifest_file=path,
        key_path=key,
        now=1798803600,
        min_age_hours=0,
    )
    assert result["files_deleted"] == 1
    assert not (root / PATHS[0]).exists()
    assert (root / PATHS[1]).exists() and (root / PATHS[2]).exists()
    recorded = record_delete(approved, result, db_path=db)
    assert recorded["marked"] == 1 and recorded["matches_result"] is True
    # The deleted row stays as a tombstone; survivors remain live.
    conn = sqlite3.connect(db)
    rows = dict(
        conn.execute("select relative_path, gone_at from files order by 1").fetchall()
    )
    conn.close()
    assert rows[PATHS[0]] is not None and rows[PATHS[2]] is None
    assert result["catalog_updated"] is False
    assert (out_dir / (path.stem + ".result.json")).is_file()
    with pytest.raises(ReclaimError, match="owner delete queue is empty"):
        build_manifest_from_marks(db)
