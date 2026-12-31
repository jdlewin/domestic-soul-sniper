"""GSD-345: gated dedupe reclaim — manifests, dry runs, approval, gated delete.

All files are synthetic and made inside the test (no real photos).  The local
stand-in folder drives the same rules the NAS script enforces, and one test
drives the SSH branch through the shipped NAS-side deleter on this machine.
Nothing in these tests touches the real NAS.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, reclaim
from domestic_soul_sniper.catalog import catalog_stats, classify_path, init_catalog
from domestic_soul_sniper.dupes import duplicate_report
from domestic_soul_sniper.reclaim import (
    RECLAIM_CONFIRM,
    ReclaimError,
    approve_manifest,
    build_manifest,
    delete_manifest,
    dry_run_manifest,
    list_sha256,
    load_manifest,
    manifest_summary,
    record_delete,
    write_manifest,
)
from domestic_soul_sniper.scoreboard import build_snapshot, history_row_from_snapshot

SOURCE = "Unprocessed Photos"
NAS_ROOT = "/volume1/Family Photos/Unprocessed Photos"


@pytest.fixture(autouse=True)
def approval_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Each test gets its own approval signing key, never the real one."""
    key = tmp_path / "reclaim-approval.key"
    monkeypatch.setenv("DSS_RECLAIM_APPROVAL_KEY", str(key))
    return key


def _insert(
    conn: sqlite3.Connection,
    relative_path: str,
    *,
    size_bytes: int,
    source: str = SOURCE,
    sha256: str | None = None,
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
            "2026-12-19T00:00:00Z" if sha256 else None,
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


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Synthetic share: one group whose keeper sits in the target month, one group
# whose keeper sits in an earlier year, one copy outside the target month.
# ---------------------------------------------------------------------------

A = b"A" * 100
B = b"B" * 200

FILES = {
    # group A: keeper is the 2014 file in the target folder-month
    "2014/2014-03/a.jpg": A,
    "2014/2014-03/a-1.jpg": A,
    "2016/2016-12/a.jpg": A,
    # group B: keeper is the 2012 file; the 2014 copy is the target month
    "2012/2012-01/b.jpg": B,
    "2014/2014-03/b.jpg": B,
}


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    db = _make_db(tmp_path)
    root = tmp_path / "nas-share"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO scan_runs (source, root_path, started_at, status) "
            "VALUES (?, ?, ?, ?)",
            (SOURCE, NAS_ROOT, "2026-12-19T00:00:00Z", "completed"),
        )
        for rel, data in FILES.items():
            _write(root, rel, data)
            _insert(conn, rel, size_bytes=len(data), sha256=_sha(data))
        conn.commit()
    finally:
        conn.close()
    return db, root


def _manifest(db: Path, **kwargs):
    kwargs.setdefault("source", SOURCE)
    kwargs.setdefault("month", "2014-03")
    kwargs.setdefault("folder", "2014/2014-03")
    return build_manifest(db, **kwargs)


# ---------------------------------------------------------------------------
# Manifest: copies only, keeper never listed, byte-exact totals
# ---------------------------------------------------------------------------


def test_manifest_lists_only_copies_and_matches_the_report(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)

    manifest = _manifest(db)

    assert manifest["kind"] == reclaim.MANIFEST_KIND
    assert manifest["scope"] == {
        "source": SOURCE,
        "folder": "2014/2014-03",
        "folder_month": "2014-03",
    }
    listed = [e["relative_path"] for e in manifest["entries"]]
    # Copy in the target month, and the copy whose keeper lives in 2012.
    assert listed == ["2014/2014-03/a-1.jpg", "2014/2014-03/b.jpg"]
    # The keeper in the same folder-month stays off the list.
    assert "2014/2014-03/a.jpg" not in listed
    # The copy that lives in another folder-month is not this folder's job.
    assert "2016/2016-12/a.jpg" not in listed
    assert manifest["keeper_rule"] == reclaim.KEEPER_RULE
    assert manifest["totals"] == {
        "copies": 2,
        "bytes": len(A) + len(B),
        "gb": 0.0,
        "groups": 2,
    }
    assert manifest["totals"]["bytes"] == manifest["report_totals"]["bytes"]
    assert manifest["totals"]["copies"] == manifest["report_totals"]["copies"]
    assert manifest["entries"][0]["keeper"] == {
        "source": SOURCE,
        "relative_path": "2014/2014-03/a.jpg",
    }
    assert manifest["entries"][1]["keeper"] == {
        "source": SOURCE,
        "relative_path": "2012/2012-01/b.jpg",
    }
    assert manifest["list_sha256"] == list_sha256(manifest)
    # Building a manifest deletes nothing.
    assert (tmp_path / "nas-share" / "2014/2014-03/a-1.jpg").is_file()


def test_manifest_refuses_unknown_month_and_ambiguous_folder(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)

    with pytest.raises(ReclaimError, match="no reclaimable duplicate copies"):
        _manifest(db, month="2021-07", folder=None)
    with pytest.raises(ReclaimError, match="no folder-month"):
        _manifest(db, month="2014-03", folder="2014/2014-99")
    with pytest.raises(ReclaimError, match="month wants YYYY-MM"):
        _manifest(db, month="March 2014")


def test_manifest_refuses_a_folder_month_that_holds_only_the_keeper(
    tmp_path: Path,
) -> None:
    db, _ = _seed(tmp_path)

    # 2012-01 holds only group B's keeper, so there is nothing to list.
    with pytest.raises(ReclaimError, match="no reclaimable duplicate copies"):
        _manifest(db, month="2012-01", folder="2012/2012-01")


def test_manifest_picks_the_folder_when_a_month_has_only_one(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)

    manifest = _manifest(db, folder=None)

    assert manifest["scope"]["folder"] == "2014/2014-03"


def test_manifest_refuses_an_ambiguous_month_and_takes_the_folder_flag(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    conn = sqlite3.connect(db)
    try:
        # Two different folders carry the same 2014-03 month label.
        for rel in (
            "2014/2014-03/x.jpg",
            "2014/2014-03/backup/2014-03/x-1.jpg",
        ):
            _insert(conn, rel, size_bytes=len(A), sha256=_sha(A))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ReclaimError, match="several folders for 2014-03"):
        _manifest(db, folder=None)
    manifest = _manifest(db, folder="2014/2014-03/backup/2014-03")
    assert [e["relative_path"] for e in manifest["entries"]] == [
        "2014/2014-03/backup/2014-03/x-1.jpg"
    ]
    assert manifest["totals"]["bytes"] == len(A)


# ---------------------------------------------------------------------------
# Dry run: counts, exact bytes, catalog agreement, nothing deleted
# ---------------------------------------------------------------------------


def test_dry_run_reports_totals_and_checks_the_catalog(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    manifest = _manifest(db)

    payload = dry_run_manifest(manifest, db_path=db)

    assert payload["dry_run"] is True
    assert payload["deleted"] == 0
    assert payload["copies"] == 2
    assert payload["bytes"] == len(A) + len(B)
    assert payload["totals_match_report"] is True
    assert payload["totals_match_entries"] is True
    assert payload["catalog"]["checked"] == 2
    assert payload["catalog"]["ok"] is True
    assert payload["problems"] == []
    assert payload["ok"] is True
    assert payload["approved"] is False
    assert [s["relative_path"] for s in payload["sample"]] == [
        "2014/2014-03/a-1.jpg",
        "2014/2014-03/b.jpg",
    ]
    for rel in ("2014/2014-03/a-1.jpg", "2014/2014-03/b.jpg", "2014/2014-03/a.jpg"):
        assert (root / rel).is_file()


def test_dry_run_catches_a_stale_manifest_when_the_catalog_moves(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)
    conn = sqlite3.connect(db)
    try:
        # The keeper leaves the catalog: the listed copy becomes the keeper.
        conn.execute(
            "DELETE FROM files WHERE relative_path = ?", ("2014/2014-03/a.jpg",)
        )
        conn.commit()
    finally:
        conn.close()

    payload = dry_run_manifest(manifest, db_path=db)

    assert payload["ok"] is False
    assert payload["catalog"]["ok"] is False
    assert any("group keeper" in p for p in payload["problems"])


def test_dry_run_does_not_need_a_catalog(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)

    payload = dry_run_manifest(_manifest(db))

    assert payload["ok"] is True
    assert payload["catalog"] is None


# ---------------------------------------------------------------------------
# Manifest files and the owner approval gate
# ---------------------------------------------------------------------------


def test_manifest_round_trips_through_a_file(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)

    path = write_manifest(manifest, tmp_path / "manifests")
    loaded = load_manifest(path)

    assert path.name == "2014-03-unprocessed-photos-2014-2014-03.json"
    assert loaded["list_sha256"] == manifest["list_sha256"]
    assert loaded["entries"] == manifest["entries"]


def test_manifest_file_must_not_have_a_hand_edited_list(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)
    path = write_manifest(manifest, tmp_path / "manifests")
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["entries"] = raw["entries"][:1]
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ReclaimError, match="list changed after it was written"):
        load_manifest(path)


def test_approve_requires_a_name_and_stamps_the_list_hash(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)
    path = write_manifest(manifest, tmp_path / "manifests")

    with pytest.raises(ReclaimError, match="approver name is required"):
        approve_manifest(path, approver="  ", now=1_700_000_000)

    approved = approve_manifest(
        path, approver="JD", note="looked at the list", now=1_700_000_000
    )

    assert approved["approval"]["approver"] == "JD"
    assert approved["approval"]["note"] == "looked at the list"
    assert approved["approval"]["list_sha256"] == manifest["list_sha256"]
    assert approved["approval"]["approved_at"] == "2023-11-14T22:13:20+00:00"
    assert approved["approval"]["copies"] == 2
    assert len(approved["approval"]["signature"]) == 64
    # The stamp is on disk, not only in memory.
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["approval"]["approver"] == "JD"


def test_approval_key_is_a_private_file_outside_the_manifest_folder(
    tmp_path: Path, approval_key: Path
) -> None:
    db, _ = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")

    approve_manifest(path, approver="JD", now=1_700_000_000)

    assert approval_key.is_file()
    assert approval_key.stat().st_mode & 0o777 == 0o600
    assert path.parent not in approval_key.parents
    assert approval_key.read_text(encoding="utf-8").strip() != ""


def test_hand_written_approval_block_is_refused_and_deletes_nothing(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    # Forge the sign-off by pasting an approval block into the list file.
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["approval"] = {
        "approver": "JD",
        "approved_at": "2023-11-14T22:13:20+00:00",
        "note": "forged",
        "list_sha256": raw["list_sha256"],
        "copies": 2,
        "bytes": len(A) + len(B),
    }
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ReclaimError, match="approval is not signed"):
        delete_manifest(
            load_manifest(path),
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()
    assert (root / "2014/2014-03/b.jpg").is_file()


def test_forged_signature_and_edited_approver_are_refused(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approve_manifest(path, approver="JD", now=1_700_000_000)
    approved = json.loads(path.read_text(encoding="utf-8"))

    forged = json.loads(json.dumps(approved))
    forged["approval"]["signature"] = "0" * 64
    path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ReclaimError, match="signature does not match"):
        delete_manifest(
            load_manifest(path),
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )

    renamed = json.loads(json.dumps(approved))
    renamed["approval"]["approver"] = "Someone Else"
    path.write_text(json.dumps(renamed), encoding="utf-8")
    with pytest.raises(ReclaimError, match="signature does not match"):
        delete_manifest(
            load_manifest(path),
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()
    assert (root / "2014/2014-03/b.jpg").is_file()


def test_delete_refuses_when_the_approval_key_is_missing(
    tmp_path: Path, approval_key: Path
) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approved = approve_manifest(path, approver="JD", now=1_700_000_000)
    approval_key.unlink()

    with pytest.raises(ReclaimError, match="approval key not found"):
        delete_manifest(
            approved,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()


def test_approval_stops_matching_when_the_list_is_rebuilt(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)
    path = write_manifest(manifest, tmp_path / "manifests")
    approve_manifest(path, approver="JD", now=1_700_000_000)

    # Same scope, one fewer copy, and a fresh list hash: the approval on file
    # was given for a different list and no longer matches.
    rebuilt = _manifest(db)
    rebuilt["entries"] = rebuilt["entries"][:1]
    rebuilt["totals"]["copies"] = 1
    rebuilt["totals"]["bytes"] = len(A)
    rebuilt["list_sha256"] = list_sha256(rebuilt)
    rebuilt["approval"] = json.loads(path.read_text(encoding="utf-8"))["approval"]

    with pytest.raises(ReclaimError, match="approval was given for a different list"):
        delete_manifest(
            rebuilt,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(tmp_path / "nas-share"),
        )


# ---------------------------------------------------------------------------
# Gated delete — every gate before a single file goes
# ---------------------------------------------------------------------------


def test_delete_refuses_without_owner_approval(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    manifest = _manifest(db)

    with pytest.raises(ReclaimError, match="no owner approval"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()


def test_delete_refuses_without_the_confirm_word(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    manifest = _manifest(db)
    path = write_manifest(manifest, tmp_path / "manifests")
    manifest = approve_manifest(path, approver="JD", now=1_700_000_000)

    for wrong in (None, "", "delete", "DELETE "):
        with pytest.raises(ReclaimError, match="confirmation required"):
            delete_manifest(
                manifest,
                confirm=wrong,
                db_path=db,
                local_root=str(root),
            )
    assert (root / "2014/2014-03/a-1.jpg").is_file()


def test_delete_refuses_when_reviewed_totals_changed(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    manifest = approve_manifest(path, approver="JD", now=1_700_000_000)

    with pytest.raises(ReclaimError, match="list changed"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
            expected_files=3,
        )
    with pytest.raises(ReclaimError, match="bytes changed"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
            expected_bytes=1,
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()


def test_delete_refuses_until_the_approval_is_old_enough(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approved_at = 1_700_000_000
    manifest = approve_manifest(path, approver="JD", now=approved_at)
    manifest = load_manifest(path)

    with pytest.raises(ReclaimError, match="refusing to delete: approval is"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
            min_age_hours=24,
            now=approved_at + 3600,
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()

    result = delete_manifest(
        manifest,
        confirm=RECLAIM_CONFIRM,
        db_path=db,
        local_root=str(root),
        min_age_hours=24,
        now=approved_at + 25 * 3600,
    )
    assert result["cooling_off"]["enforced"] is True
    assert result["files_deleted"] == 2


def test_delete_refuses_when_the_catalog_no_longer_agrees(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    manifest = approve_manifest(path, approver="JD", now=1_700_000_000)
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM files WHERE relative_path = ?", ("2014/2014-03/a.jpg",))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ReclaimError, match="catalog disagrees"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
        )
    assert (root / "2014/2014-03/a-1.jpg").is_file()


def test_delete_removes_only_listed_copies_on_a_local_stand_in(tmp_path: Path) -> None:
    db, root = _seed(tmp_path)
    out_dir = tmp_path / "manifests"
    path = write_manifest(_manifest(db), out_dir)
    approve_manifest(path, approver="JD", now=1_700_000_000)
    manifest = load_manifest(path)

    result = delete_manifest(
        manifest,
        confirm=RECLAIM_CONFIRM,
        db_path=db,
        local_root=str(root),
        expected_files=2,
        expected_bytes=len(A) + len(B),
        manifest_file=path,
    )

    assert result["dry_run"] is False
    assert result["transport"]["mode"] == "local"
    assert result["files_deleted"] == 2
    assert result["bytes_freed"] == len(A) + len(B)
    assert result["files_missing"] == 0
    assert result["files_size_mismatch"] == 0
    assert result["files_refused"] == 0
    assert result["errors"] == []
    assert sorted(result["deleted"]) == [
        "2014/2014-03/a-1.jpg",
        "2014/2014-03/b.jpg",
    ]
    # Every keeper survives, and so does the copy in another month.
    for keep in ("2014/2014-03/a.jpg", "2012/2012-01/b.jpg", "2016/2016-12/a.jpg"):
        assert (root / keep).is_file(), keep
    assert not (root / "2014/2014-03/a-1.jpg").exists()
    assert not (root / "2014/2014-03/b.jpg").exists()
    # The result record lands next to the manifest.
    record = json.loads(Path(result["result_path"]).read_text(encoding="utf-8"))
    assert record["bytes_freed"] == len(A) + len(B)
    assert record["approval"]["approver"] == "JD"
    assert record["cooling_off"]["enforced"] is False
    # A spent result ledger prevents the same approved list from firing twice.
    with pytest.raises(ReclaimError, match="already has a delete result"):
        delete_manifest(
            manifest,
            confirm=RECLAIM_CONFIRM,
            db_path=db,
            local_root=str(root),
            manifest_file=path,
        )


def test_delete_skips_a_file_whose_size_changed_since_the_catalog(
    tmp_path: Path,
) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approve_manifest(path, approver="JD", now=1_700_000_000)
    manifest = load_manifest(path)
    (root / "2014/2014-03/a-1.jpg").write_bytes(b"Z" * 7)

    result = delete_manifest(
        manifest,
        confirm=RECLAIM_CONFIRM,
        db_path=db,
        local_root=str(root),
    )

    assert result["files_size_mismatch"] == 1
    assert result["files_deleted"] == 1
    assert result["bytes_freed"] == len(B)
    assert (root / "2014/2014-03/a-1.jpg").is_file()
    assert any("size mismatch" in e["error"] for e in result["errors"])


# ---------------------------------------------------------------------------
# SSH branch, driven through the shipped NAS-side deleter on this machine
# ---------------------------------------------------------------------------


def _ssh_stand_in(monkeypatch: pytest.MonkeyPatch, nas_root: Path, host: str = "nas-test"):
    calls: list[list[str]] = []

    def fake_ssh(
        host_: str, command: str, *, check: bool = True, input_text=None, timeout=None
    ):
        calls.append([host_, command, str(timeout)])
        parts = shlex.split(command)
        if parts[:2] == ["python3", "-c"]:
            script, root = parts[2], parts[3]
            local_root = (
                nas_root / root[len(NAS_ROOT) :].lstrip("/")
                if root.startswith(NAS_ROOT)
                else Path(root)
            )
            proc = subprocess.run(
                [sys.executable, "-c", script, str(local_root)],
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

    monkeypatch.setattr(reclaim, "_ssh_run", fake_ssh)
    return calls


def test_delete_over_ssh_uses_the_shipped_deleter_and_share_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approve_manifest(path, approver="JD", now=1_700_000_000)
    manifest = load_manifest(path)
    calls = _ssh_stand_in(monkeypatch, root)

    result = delete_manifest(
        manifest,
        confirm=RECLAIM_CONFIRM,
        db_path=db,
        host="nas-test",
        python="python3",
    )

    assert result["transport"]["mode"] == "ssh"
    assert result["transport"]["host"] == "nas-test"
    assert result["transport"]["root"] == NAS_ROOT
    assert result["files_deleted"] == 2
    assert result["bytes_freed"] == len(A) + len(B)
    assert len(calls) == 1
    assert calls[0][0] == "nas-test"
    assert shlex.split(calls[0][1])[3] == NAS_ROOT
    assert not (root / "2014/2014-03/a-1.jpg").exists()
    assert (root / "2014/2014-03/a.jpg").is_file()
    assert (root / "2012/2012-01/b.jpg").is_file()


def test_ssh_deleter_refuses_paths_outside_the_share_root(tmp_path: Path) -> None:
    root = tmp_path / "nas-share"
    outside = tmp_path / "outside.jpg"
    root.mkdir()
    outside.write_bytes(b"X" * 5)
    entries = [
        {"relative_path": "../outside.jpg", "size_bytes": 5},
        {"relative_path": "2014/2014-03/a.jpg", "size_bytes": 5},
    ]

    results = reclaim._delete_local(root, entries)

    assert results[0]["status"] == "refused"
    assert results[1]["status"] == "missing"
    assert outside.is_file()


def test_remote_script_refuses_unsafe_paths_and_wrong_sizes(tmp_path: Path) -> None:
    root = tmp_path / "nas-share"
    inside = _write(root, "2014/2014-03/a.jpg", b"A" * 10)
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"X" * 10)
    lines = "".join(
        json.dumps({"p": p, "s": s}) + "\n"
        for p, s in (
            ("2014/2014-03/a.jpg", 999),
            ("../outside.jpg", 10),
            ("/etc/passwd", 10),
            ("2014/2014-03/never-there.jpg", 10),
        )
    )
    proc = subprocess.run(
        [sys.executable, "-c", reclaim._NAS_DELETE_SCRIPT, str(root)],
        input=lines,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert [r["status"] for r in rows] == [
        "size_mismatch",
        "refused",
        "refused",
        "missing",
    ]
    assert inside.is_file()
    assert outside.is_file()


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_manifest_dry_run_approve_delete_flow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db, root = _seed(tmp_path)
    out_dir = tmp_path / "manifests"

    assert (
        cli.main(
            [
                "reclaim",
                "manifest",
                "--db",
                str(db),
                "--source",
                SOURCE,
                "--folder",
                "2014/2014-03",
                "--month",
                "2014-03",
                "--out",
                str(out_dir),
                "--json",
            ]
        )
        == 0
    )
    built = json.loads(capsys.readouterr().out)
    manifest_path = Path(built["path"])
    assert manifest_path.is_file()
    assert built["totals"]["copies"] == 2
    assert built["totals"]["bytes"] == len(A) + len(B)

    assert (
        cli.main(
            [
                "reclaim",
                "dry-run",
                "--manifest",
                str(manifest_path),
                "--db",
                str(db),
                "--json",
            ]
        )
        == 0
    )
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["deleted"] == 0
    assert dry["ok"] is True
    assert dry["copies"] == 2
    assert dry["bytes"] == len(A) + len(B)
    assert (root / "2014/2014-03/a-1.jpg").is_file()

    assert (
        cli.main(
            [
                "reclaim",
                "delete",
                "--manifest",
                str(manifest_path),
                "--db",
                str(db),
                "--root",
                str(root),
                "--confirm",
                RECLAIM_CONFIRM,
                "--json",
            ]
        )
        != 0
    )
    assert "no owner approval" in capsys.readouterr().err
    assert (root / "2014/2014-03/a-1.jpg").is_file()

    assert (
        cli.main(
            [
                "reclaim",
                "approve",
                "--manifest",
                str(manifest_path),
                "--approver",
                "JD",
                "--json",
            ]
        )
        == 0
    )
    approved = json.loads(capsys.readouterr().out)
    assert approved["approval"]["approver"] == "JD"

    assert (
        cli.main(
            [
                "reclaim",
                "delete",
                "--manifest",
                str(manifest_path),
                "--db",
                str(db),
                "--root",
                str(root),
                "--confirm",
                RECLAIM_CONFIRM,
                "--expected-files",
                "2",
                "--json",
            ]
        )
        == 0
    )
    deleted = json.loads(capsys.readouterr().out)
    assert deleted["files_deleted"] == 2
    assert deleted["bytes_freed"] == len(A) + len(B)
    assert not (root / "2014/2014-03/a-1.jpg").exists()
    assert (root / "2014/2014-03/a.jpg").is_file()


def test_cli_dry_run_human_output_names_copies_and_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db, _ = _seed(tmp_path)
    out_dir = tmp_path / "manifests"
    assert (
        cli.main(
            [
                "reclaim",
                "manifest",
                "--db",
                str(db),
                "--source",
                SOURCE,
                "--month",
                "2014-03",
                "--out",
                str(out_dir),
            ]
        )
        == 0
    )
    human = capsys.readouterr().out
    assert "copies:   2 files" in human
    assert f"{len(A) + len(B)} bytes" in human
    assert "nothing was deleted" in human
    manifest_path = out_dir / "2014-03-unprocessed-photos-2014-2014-03.json"

    assert (
        cli.main(["reclaim", "dry-run", "--manifest", str(manifest_path), "--db", str(db)])
        == 0
    )
    dry = capsys.readouterr().out
    assert "deleted: 0 (dry run)" in dry
    assert "report:  totals match = True" in dry


def test_manifest_summary_flags_a_report_mismatch(tmp_path: Path) -> None:
    db, _ = _seed(tmp_path)
    manifest = _manifest(db)
    manifest["report_totals"]["bytes"] += 1
    manifest["list_sha256"] = list_sha256(manifest)

    summary = manifest_summary(manifest)

    assert summary["totals_match_entries"] is True
    assert summary["totals_match_report"] is False
    with pytest.raises(ReclaimError, match="totals do not match the report"):
        path = write_manifest(manifest, tmp_path / "manifests")
        approve_manifest(path, approver="JD")


# ---------------------------------------------------------------------------
# Step after the delete (GSD-345): mark the rows gone, scoreboard freed GB
# ---------------------------------------------------------------------------


def _approved_delete(tmp_path: Path):
    db, root = _seed(tmp_path)
    path = write_manifest(_manifest(db), tmp_path / "manifests")
    approve_manifest(path, approver="JD", now=1_700_000_000)
    manifest = load_manifest(path)
    result = delete_manifest(
        manifest,
        confirm=RECLAIM_CONFIRM,
        db_path=db,
        local_root=str(root),
        manifest_file=path,
    )
    assert result["files_deleted"] == 2
    return db, root, path, manifest, result


def test_record_marks_only_deleted_rows_gone_and_updates_totals(tmp_path: Path) -> None:
    db, _, _, manifest, result = _approved_delete(tmp_path)
    before = catalog_stats(db)["totals"]
    assert before["files"] == 5

    out = record_delete(manifest, result, db_path=db)

    assert out["marked"] == 2
    assert out["already_gone"] == 0
    assert out["missing_rows"] == 0
    assert out["bytes_marked"] == len(A) + len(B)
    assert out["matches_result"] is True
    assert out["live_files_before"] == 5
    assert out["live_files_after"] == 3
    assert out["live_bytes_freed"] == len(A) + len(B)
    assert sorted(out["paths_recorded"]) == [
        "2014/2014-03/a-1.jpg",
        "2014/2014-03/b.jpg",
    ]
    # Rows stay in the table as tombstones; the keeper rows stay live.
    conn = sqlite3.connect(db)
    rows = dict(
        conn.execute(
            "SELECT relative_path, gone_at FROM files WHERE source = ?", (SOURCE,)
        ).fetchall()
    )
    reasons = [
        r[0]
        for r in conn.execute(
            "SELECT gone_reason FROM files WHERE gone_at IS NOT NULL"
        ).fetchall()
    ]
    conn.close()
    assert rows["2014/2014-03/a-1.jpg"] == result["deleted_at"]
    assert rows["2014/2014-03/b.jpg"] == result["deleted_at"]
    assert rows["2014/2014-03/a.jpg"] is None
    assert rows["2012/2012-01/b.jpg"] is None
    assert reasons == [manifest["manifest_id"]] * 2
    # Live totals drop by exactly the deleted bytes.
    after = catalog_stats(db)["totals"]
    assert after["files"] == 3
    assert before["bytes"] - after["bytes"] == len(A) + len(B)
    # The freed copy leaves the duplicate report; the surviving group stays.
    dupes = duplicate_report(db, source=SOURCE)
    assert dupes["totals"]["reclaimable_bytes"] == len(A)
    # The scoreboard carries the freed bytes.
    snapshot = build_snapshot(db)
    assert snapshot["reclaimed"] == {
        "files": 2,
        "bytes": len(A) + len(B),
        "gb": 0.0,
    }
    row = history_row_from_snapshot(snapshot, "2026-12-30")
    assert row["gb_freed"] == round((len(A) + len(B)) / 1_000_000_000, 3)


def test_record_is_idempotent_and_reports_rows_already_gone(tmp_path: Path) -> None:
    db, _, _, manifest, result = _approved_delete(tmp_path)

    first = record_delete(manifest, result, db_path=db)
    second = record_delete(manifest, result, db_path=db)

    assert first["marked"] == 2
    assert second["marked"] == 0
    assert second["already_gone"] == 2
    assert second["live_files_after"] == first["live_files_after"]
    assert second["matches_result"] is False


def test_record_refuses_unapproved_and_foreign_results(tmp_path: Path) -> None:
    db, root, _, manifest, result = _approved_delete(tmp_path)

    unapproved = dict(manifest)
    unapproved.pop("approval")
    with pytest.raises(ReclaimError, match="no owner approval"):
        record_delete(unapproved, result, db_path=db)

    dry = dict(result, dry_run=True)
    with pytest.raises(ReclaimError, match="not a real delete result"):
        record_delete(manifest, dry, db_path=db)

    other = dict(result, manifest_id="another-manifest")
    with pytest.raises(ReclaimError, match="another manifest"):
        record_delete(manifest, other, db_path=db)

    stranger = dict(
        result,
        deleted=["2014/2014-03/a.jpg"],
        deleted_entries=[{"source": SOURCE, "relative_path": "2014/2014-03/a.jpg"}],
        files_deleted=1,
    )
    with pytest.raises(ReclaimError, match="not on the manifest"):
        record_delete(manifest, stranger, db_path=db)

    # Every refusal left the catalog as it was.
    assert catalog_stats(db)["totals"]["files"] == 5
    assert (root / "2014/2014-03/a.jpg").is_file()


def test_cli_reclaim_record_marks_the_rows_gone(tmp_path: Path, capsys) -> None:
    db, _, path, _, _ = _approved_delete(tmp_path)

    code = cli.main(["reclaim", "record", "--manifest", str(path), "--db", str(db)])
    out = capsys.readouterr().out

    assert code == 0
    assert "marked gone: rows=2" in out
    assert "files 5 -> 3" in out
    assert catalog_stats(db)["totals"]["files"] == 3
