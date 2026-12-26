"""GSD-296: immutable catalog snapshots, shard restore, manifest checks."""

from __future__ import annotations

import json
import shlex
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, snapshot
from domestic_soul_sniper.catalog import (
    _MIGRATION_V1,
    _MIGRATION_V2,
    SCHEMA_VERSION,
    apply_frame_correction,
    apply_uniform_offset,
    catalog_months,
    catalog_months_by_date,
    catalog_status,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.snapshot import (
    FILES_COLUMNS,
    SnapshotError,
    SnapshotMismatchError,
    SnapshotSchemaError,
    create_snapshot,
    load_manifest,
    merge_file_rows,
    pull_snapshot_local,
    pull_snapshot_remote,
    push_snapshot_local,
    push_snapshot_remote,
    restore_snapshot,
    verify_snapshot,
)

SOURCE = "Family Photos"


def _build_catalog(tmp_path: Path) -> Path:
    family = tmp_path / "Family Photos"
    roll = family / "2004" / "2004-01"
    roll.mkdir(parents=True)
    for name in (
        "2004-01-01T10-00-00_a.jpg",
        "2004-01-02T07-44-45_b.jpg",
        "2004-01-02T07-45-00_c.raf",
        "2004-01-03T09-00-00_d.mov",
        "notes.txt",
    ):
        (roll / name).write_bytes(b"x" * (1000 + len(name)))
    archive = tmp_path / "Photo Archive"
    month = archive / "2004" / "2004-02"
    month.mkdir(parents=True)
    (month / "2004-02-10T12-00-00_e.png").write_bytes(b"y" * 2500)

    db = tmp_path / "source.db"
    init_catalog(db)
    scan_local(family, db, source=SOURCE)
    scan_local(archive, db, source="Photo Archive")

    # One roll-wide user offset and one per-frame user override.
    apply_uniform_offset(db, offset_seconds=-3600, source=SOURCE, month="2004-01")
    apply_frame_correction(
        db,
        frame="2004/2004-01/2004-01-02T07-44-45_b.jpg",
        corrected_dt="2004-01-02 06:44:45",
        source=SOURCE,
    )
    return db


def _rows(db: Path) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT {', '.join(FILES_COLUMNS)} FROM files ORDER BY source, relative_path"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _copy_snapshot(src: Path, dest: Path) -> Path:
    shutil.copytree(src, dest)
    return dest


def test_push_then_restore_reproduces_counts_and_month_aggregates(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    before_counts = catalog_status(db)["counts"]
    before_rows = _rows(db)
    before_months = catalog_months(db)["months"]
    before_by_date = catalog_months_by_date(db)

    snapshot = tmp_path / "snap-1"
    created = create_snapshot(db, snapshot, snapshot_id="20261218T185500Z")
    manifest = load_manifest(snapshot)

    assert created["schema_version"] == SCHEMA_VERSION >= 4
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["merge_protocol"] == "shard-merge-v1"
    assert manifest["counts"] == before_counts
    assert manifest["schema_version"] == SCHEMA_VERSION
    # One shard per (source, folder path), keyed and checksummed in the manifest.
    chunks = {(s["source"], s["chunk_path"]) for s in manifest["shards"]}
    assert (SOURCE, "2004/2004-01") in chunks
    assert ("Photo Archive", "2004/2004-02") in chunks
    assert sum(s["rows"] for s in manifest["shards"]) == before_counts["files"]
    assert all(s["sha256"] in manifest["blobs"].values() for s in manifest["shards"])
    assert manifest["per_extension"]["jpg"]["files"] == 2

    # Push to a local stand-in for the NAS control folder, then pull on a
    # fresh machine path and restore into an empty catalog path.
    control = tmp_path / "control"
    pushed = push_snapshot_local(snapshot, control)
    assert pushed["verified"] is True
    assert (control / "20261218T185500Z" / "manifest.json").is_file()

    pulled = pull_snapshot_local(control, tmp_path / "store")
    assert pulled["snapshot_id"] == "20261218T185500Z"
    assert (Path(pulled["path"]) / "manifest.json").is_file()

    restored_db = tmp_path / "restored.db"
    result = restore_snapshot(pulled["path"], restored_db)
    assert result["verified"] is True
    assert result["rows_restored"] == before_counts["files"]

    after_status = catalog_status(restored_db)
    assert after_status["counts"] == before_counts
    assert after_status["schema_version"] == SCHEMA_VERSION
    assert catalog_months(restored_db)["months"] == before_months
    after_by_date = catalog_months_by_date(restored_db)
    assert after_by_date["months"] == before_by_date["months"]
    assert after_by_date["undated"] == before_by_date["undated"]
    assert _rows(restored_db) == before_rows

    # User date fixes survive the round trip and still win over scan dates.
    corrected = {
        (row["source"], row["relative_path"]): row
        for row in _rows(restored_db)
        if row["corrected_source"] in ("user-uniform", "user-frame")
    }
    assert (
        corrected[(SOURCE, "2004/2004-01/2004-01-02T07-44-45_b.jpg")]["corrected_dt"]
        == "2004-01-02T06:44:45"
    )


def test_restore_refuses_version_2_snapshot_loudly(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    snapshot = tmp_path / "v3-snap"
    create_snapshot(db, snapshot, snapshot_id="20261218T190000Z")

    # A snapshot written by schema-version-2 code (or a tampered manifest).
    v2_snap = _copy_snapshot(snapshot, tmp_path / "v2-snap")
    manifest_path = v2_snap / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = 2
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    target = tmp_path / "should-not-exist.db"
    with pytest.raises(SnapshotSchemaError) as excinfo:
        restore_snapshot(v2_snap, target)
    message = str(excinfo.value)
    assert "version 2" in message
    assert f"version {SCHEMA_VERSION}" in message
    assert "refusing" in message.lower()
    assert not target.exists()

    code = cli.main(["catalog", "restore", str(v2_snap), "--db", str(target)])
    assert code == 1
    assert not target.exists()


def test_restore_refuses_newer_schema_version(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    snapshot = tmp_path / "snap"
    create_snapshot(db, snapshot, snapshot_id="20261218T190500Z")
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = SCHEMA_VERSION + 1
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    with pytest.raises(SnapshotSchemaError, match="(?i)refusing"):
        restore_snapshot(snapshot, tmp_path / "restored.db")


def test_create_snapshot_refuses_v2_catalog(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(_MIGRATION_V1)
    conn.executescript(_MIGRATION_V2)
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    with pytest.raises(SnapshotSchemaError, match="schema version 2"):
        create_snapshot(db, tmp_path / "snap", snapshot_id="20261218T191000Z")


def test_manifest_mismatch_detected(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    snapshot = tmp_path / "snap"
    create_snapshot(db, snapshot, snapshot_id="20261218T191500Z")
    assert verify_snapshot(snapshot)["schema_version"] == SCHEMA_VERSION

    # Blob checksum mismatch (a byte changed after the manifest was written).
    tampered_blob = _copy_snapshot(snapshot, tmp_path / "bad-blob")
    files_blob = tampered_blob / "files.jsonl.gz"
    files_blob.write_bytes(files_blob.read_bytes() + b"x")
    with pytest.raises(SnapshotMismatchError, match="checksum mismatch"):
        restore_snapshot(tampered_blob, tmp_path / "bad-target.db")
    assert not (tmp_path / "bad-target.db").exists()

    # Shard checksum mismatch.
    tampered_shard = _copy_snapshot(snapshot, tmp_path / "bad-shard")
    shard = next((tampered_shard / "shards").rglob("*.jsonl.gz"))
    shard.write_bytes(shard.read_bytes() + b"x")
    with pytest.raises(SnapshotMismatchError, match="checksum mismatch"):
        verify_snapshot(tampered_shard)

    # Manifest count edited without touching the blobs.
    tampered_counts = _copy_snapshot(snapshot, tmp_path / "bad-counts")
    manifest_path = tampered_counts / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"]["files"] += 1
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    with pytest.raises(SnapshotMismatchError):
        verify_snapshot(tampered_counts)


def test_push_is_immutable(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    snapshot = tmp_path / "snap"
    create_snapshot(db, snapshot, snapshot_id="20261218T192000Z")
    control = tmp_path / "control"
    push_snapshot_local(snapshot, control)

    with pytest.raises(SnapshotError, match="immutable"):
        push_snapshot_local(snapshot, control)

    with pytest.raises(SnapshotError, match="immutable"):
        create_snapshot(db, snapshot, snapshot_id="20261218T192001Z")


def test_restore_refuses_to_clobber_existing_catalog_unless_forced(tmp_path: Path) -> None:
    db = _build_catalog(tmp_path)
    snapshot = tmp_path / "snap"
    create_snapshot(db, snapshot, snapshot_id="20261218T192500Z")

    with pytest.raises(SnapshotError, match="refusing to overwrite"):
        restore_snapshot(snapshot, db)

    restored = restore_snapshot(snapshot, db, force=True)
    assert restored["verified"] is True
    assert catalog_status(db)["counts"] == load_manifest(snapshot)["counts"]


def test_shard_merge_rules_keep_user_corrections_over_scan_dates() -> None:
    base = {
        "source": SOURCE,
        "relative_path": "2004/2004-01/a.jpg",
        "folder": "2004/2004-01",
        "filename": "a.jpg",
        "extension": "jpg",
        "size_bytes": 100,
        "mtime": 1.0,
        "corrected_dt": "2004-01-01T10:00:00",
        "corrected_source": "filename",
        "confidence": 0.9,
        "date_confidence_label": "high",
        "sha256": None,
        "hashed_at": None,
        "session_ref": None,
        "last_scan_run_id": 1,
        "updated_at": "2026-01-01T00:00:00Z",
    }
    scan_newer = {**base, "size_bytes": 222, "updated_at": "2026-06-01T00:00:00Z"}
    user_older = {
        **base,
        "corrected_dt": "1999-12-31T23:00:00",
        "corrected_source": "user-frame",
        "confidence": 1.0,
        "sha256": "abc123",
        "updated_at": "2026-02-01T00:00:00Z",
    }
    merged = merge_file_rows([user_older, scan_newer])
    assert len(merged) == 1
    row = merged[0]
    # Scan fields come from the newer scan row.
    assert row["size_bytes"] == 222
    # The user correction wins over the newer scan-derived filename date.
    assert row["corrected_source"] == "user-frame"
    assert row["corrected_dt"] == "1999-12-31T23:00:00"
    assert row["confidence"] == 1.0
    # Enrichment fields keep the non-null value.
    assert row["sha256"] == "abc123"

    # Two colliding user fixes: the most recently updated one wins.
    user_newer = {
        **user_older,
        "corrected_dt": "2004-01-02T00:00:00",
        "corrected_source": "user-uniform",
        "updated_at": "2026-03-01T00:00:00Z",
    }
    merged = merge_file_rows([user_older, user_newer])
    assert merged[0]["corrected_dt"] == "2004-01-02T00:00:00"
    assert merged[0]["corrected_source"] == "user-uniform"


def test_remote_push_and_pull_use_ssh_rsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the SSH/rsync transport against a local stand-in NAS."""
    db = _build_catalog(tmp_path)
    snap = tmp_path / "snap"
    create_snapshot(db, snap, snapshot_id="20261218T193000Z")
    host = "nas-test"
    remote_root = "/volume1/Photo Archive/domestic-soul-sniper/catalog"
    nas = tmp_path / "nas"
    calls: list[tuple[str, ...]] = []

    def localize(raw: str) -> Path:
        assert raw.startswith(remote_root), raw
        return nas / raw[len(remote_root):].lstrip("/")

    def fake_ssh(
        h: str, cmd: str, *, check: bool = True, timeout=None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(("ssh", h, cmd))
        parts = shlex.split(cmd)
        if parts[0] == "test":
            return subprocess.CompletedProcess(cmd, 0 if localize(parts[2]).exists() else 1, "", "")
        if parts[0] == "mkdir":
            localize(parts[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if parts[0] == "cat":
            return subprocess.CompletedProcess(cmd, 0, localize(parts[1]).read_text(), "")
        if parts[0] == "ls":
            root = localize(parts[-1])
            if not root.is_dir():
                return subprocess.CompletedProcess(cmd, 1, "", "no such dir")
            names = "\n".join(sorted(child.name for child in root.iterdir())) + "\n"
            return subprocess.CompletedProcess(cmd, 0, names, "")
        raise AssertionError(f"unexpected remote command: {cmd}")

    def fake_rsync(src: str, dest: str) -> None:
        calls.append(("rsync", src, dest))
        if src.startswith(f"{host}:"):
            shutil.copytree(
                localize(src.split(":", 1)[1]), Path(dest), dirs_exist_ok=True
            )
        else:
            assert dest.startswith(f"{host}:")
            shutil.copytree(
                Path(src.rstrip("/")), localize(dest.split(":", 1)[1]), dirs_exist_ok=True
            )

    monkeypatch.setattr(snapshot, "_ssh_run", fake_ssh)
    monkeypatch.setattr(snapshot, "_rsync", fake_rsync)

    pushed = push_snapshot_remote(snap, host, remote_root)
    assert pushed["remote"] is True and pushed["verified"] is True
    assert (nas / "20261218T193000Z" / "manifest.json").is_file()
    assert any(call[0] == "ssh" and "mkdir -p" in call[2] for call in calls)
    assert any(call[0] == "rsync" for call in calls)

    with pytest.raises(SnapshotError, match="immutable"):
        push_snapshot_remote(snap, host, remote_root)

    pulled = pull_snapshot_remote(host, remote_root, tmp_path / "store")
    assert pulled["snapshot_id"] == "20261218T193000Z"
    assert pulled["remote"] is True
    assert (tmp_path / "store" / "20261218T193000Z" / "manifest.json").is_file()

    restored = tmp_path / "remote-restored.db"
    result = restore_snapshot(pulled["path"], restored)
    assert result["verified"] is True
    assert catalog_status(restored)["counts"] == load_manifest(snap)["counts"]


def test_cli_snapshot_push_pull_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _build_catalog(tmp_path)
    store = tmp_path / "store"
    control = tmp_path / "control"
    monkeypatch.setattr(
        cli, "load_config", lambda: UserConfig(snapshot_dir=str(store))
    )

    assert (
        cli.main(
            [
                "catalog",
                "snapshot",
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
    pushed = json.loads(capsys.readouterr().out)
    assert pushed["verified"] is True
    assert pushed["schema_version"] == SCHEMA_VERSION
    snapshot_id = pushed["snapshot_id"]
    assert (control / snapshot_id / "manifest.json").is_file()

    assert (
        cli.main(
            [
                "catalog",
                "snapshot",
                "--pull",
                "--root",
                str(control),
                "--out",
                str(store),
                "--json",
            ]
        )
        == 0
    )
    pulled = json.loads(capsys.readouterr().out)
    assert pulled["snapshot_id"] == snapshot_id

    restored = tmp_path / "restored.db"
    assert (
        cli.main(
            [
                "catalog",
                "restore",
                snapshot_id,
                "--snapshots-dir",
                str(store),
                "--db",
                str(restored),
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["verified"] is True
    assert catalog_status(restored)["counts"] == catalog_status(db)["counts"]
    assert catalog_months(restored)["months"] == catalog_months(db)["months"]


def test_rsync_escapes_remote_path_for_stock_macos_rsync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS rsync 2.6.9 has no --protect-args: the remote path must be escaped."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(snapshot, "_local_rsync_version", lambda: (2, 6))
    monkeypatch.setattr(snapshot.subprocess, "run", fake_run)
    snapshot._rsync("/tmp/snap/", "nas:/volume1/Photo Archive/catalog/20261218T193000Z/")
    cmd = captured["cmd"]
    assert "--protect-args" not in cmd
    assert "-s" not in cmd
    assert cmd[-2] == "/tmp/snap/"
    assert cmd[-1] == "nas:/volume1/Photo\\ Archive/catalog/20261218T193000Z/"

    captured.clear()
    snapshot._rsync("nas:/volume1/Photo Archive/catalog/x/", "/tmp/out/")
    cmd = captured["cmd"]
    assert "-s" not in cmd
    assert cmd[-2] == "nas:/volume1/Photo\\ Archive/catalog/x/"
    assert cmd[-1] == "/tmp/out/"


def test_local_rsync_version_is_read_from_rsync_version_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate reads the version line: 2.6.9 on macOS, 3.5.2 on Linux."""

    def version_run(stdout: str):
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        return fake_run

    monkeypatch.setattr(
        snapshot.subprocess,
        "run",
        version_run("rsync  version 3.5.2  protocol version 31\nCopyright (C) 1996-2024\n"),
    )
    snapshot._reset_rsync_version_cache()
    try:
        assert snapshot._local_rsync_version() == (3, 5)
        assert snapshot._rsync_supports_protect_args() is True

        monkeypatch.setattr(
            snapshot.subprocess,
            "run",
            version_run("rsync  version 2.6.9  protocol version 29\n"),
        )
        snapshot._reset_rsync_version_cache()
        assert snapshot._local_rsync_version() == (2, 6)
        assert snapshot._rsync_supports_protect_args() is False
    finally:
        snapshot._reset_rsync_version_cache()


def test_rsync_uses_protect_args_for_modern_rsync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rsync 3.x (Linux) gets -s and the unescaped remote path, push and pull."""
    captured: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(snapshot.subprocess, "run", fake_run)
    monkeypatch.setattr(snapshot, "_local_rsync_version", lambda: (3, 5))

    snapshot._rsync("/tmp/snap/", "nas:/volume1/Photo Archive/catalog/20261218T193000Z/")
    cmd = captured["cmd"]
    assert "-s" in cmd
    assert "--protect-args" not in cmd
    assert cmd[-2] == "/tmp/snap/"
    assert cmd[-1] == "nas:/volume1/Photo Archive/catalog/20261218T193000Z/"

    captured.clear()
    snapshot._rsync("nas:/volume1/Photo Archive/catalog/x/", "/tmp/out/")
    cmd = captured["cmd"]
    assert "-s" in cmd
    assert cmd[-2] == "nas:/volume1/Photo Archive/catalog/x/"
    assert cmd[-1] == "/tmp/out/"

    # Local-only runs need no -s.
    captured.clear()
    snapshot._rsync("/tmp/snap/", "/tmp/out/")
    assert "-s" not in captured["cmd"]
