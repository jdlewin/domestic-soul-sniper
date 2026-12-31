"""GSD-312: append-only shard store, incremental push/pull, merge into catalog."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, shards, snapshot
from domestic_soul_sniper.catalog import (
    SCHEMA_VERSION,
    apply_frame_correction,
    catalog_months,
    catalog_months_by_date,
    catalog_status,
    connect,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.shards import (
    SHARD_FORMAT,
    SHARD_STORE_DIRNAME,
    ShardError,
    ShardMismatchError,
    ShardSchemaError,
    active_entries,
    build_shard_payload,
    collect_chunk_rows,
    manifest_path_local,
    pull_shards_local,
    push_chunks_local,
    push_prepared_shard_local,
    push_shard_from_db_local,
    rebuild_from_store_local,
    shard_status_local,
)

SOURCE = "Family Photos"


def _make_source(base: Path, chunk: str, files: dict[str, int]) -> Path:
    """Create ``<base>/Family Photos/<chunk>/<name>`` with given byte sizes."""
    root = base / SOURCE
    folder = root / chunk
    folder.mkdir(parents=True, exist_ok=True)
    for name, size in files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * size)
    return root


def _build_db(db: Path, base: Path, chunk: str, files: dict[str, int]) -> Path:
    root = _make_source(base, chunk, files)
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    return db


def _aggregates(db: Path) -> dict:
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS rows, COALESCE(SUM(size_bytes), 0) AS bytes FROM files"
        ).fetchone()
    finally:
        conn.close()
    by_date = catalog_months_by_date(db)
    return {
        "rows": int(row["rows"]),
        "bytes": int(row["bytes"]),
        "months": catalog_months(db)["months"],
        "by_date": by_date["months"],
        "undated": by_date["undated"],
    }


def _file_rows(db: Path) -> list[dict]:
    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT source, relative_path, size_bytes, corrected_dt, corrected_source "
            "FROM files ORDER BY source, relative_path"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _manifest_lines(control: Path) -> list[dict]:
    path = manifest_path_local(control)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --------------------------------------------------------------------------
# 1. Export / import round trip, both-directions convergence, idempotency
# --------------------------------------------------------------------------


def test_shard_export_import_round_trip_and_two_machines_converge(tmp_path: Path) -> None:
    control = tmp_path / "control"
    db_a = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {
            "2004-01/2004-01-01_a.jpg": 1001,
            "2004-01/2004-01-02_b.jpg": 1002,
        },
    )
    db_b = _build_db(
        tmp_path / "b.db",
        tmp_path / "lib-b",
        "2005",
        {
            "2005-02/2005-02-03_c.raf": 2003,
            "2005-02/2005-02-04_d.mov": 2004,
        },
    )

    pushed_a = push_chunks_local(db_a, control)
    assert pushed_a["pushed"] == 1 and pushed_a["noop"] == 0
    pushed_b = push_chunks_local(db_b, control)
    assert pushed_b["pushed"] == 1 and pushed_b["noop"] == 0

    lines = _manifest_lines(control)
    assert len(lines) == 2
    for line in lines:
        assert line["format"] == SHARD_FORMAT
        assert line["format_version"] == 1
        assert line["schema_version"] == SCHEMA_VERSION
        assert line["merge_protocol"] == "shard-merge-v1"
        assert line["app_version"]
        assert line["rows"] == 2
        assert line["bytes"] > 0
        assert line["created_at"].endswith("Z")
        assert line["supersedes"] is None
        assert line["shard_id"] == line["sha256"]
        blob = control / SHARD_STORE_DIRNAME / line["path"]
        assert blob.is_file()
        assert shards._snapshot._sha256_file(blob) == line["sha256"]

    # Pushing the identical shard again is a quiet no-op, never a new line.
    again = push_chunks_local(db_a, control)
    assert again["pushed"] == 0 and again["noop"] == 1
    assert len(_manifest_lines(control)) == 2

    # Machine A pulls machine B's shard; machine B pulls machine A's shard.
    pull_a = pull_shards_local(control, db_a)
    assert pull_a["mode"] == "merge"
    assert len(pull_a["fetched"]) == 1
    assert len(pull_a["skipped"]) == 1
    assert pull_a["counts"] == {
        "rows": 4,
        "chunks": 2,
        "bytes": 1001 + 1002 + 2003 + 2004,
    }
    assert pull_a["manifest"]["rows"] == 4
    pull_b = pull_shards_local(control, db_b)
    assert len(pull_b["fetched"]) == 1
    assert pull_b["counts"]["rows"] == 4

    agg_a = _aggregates(db_a)
    agg_b = _aggregates(db_b)
    assert agg_a == agg_b
    assert agg_a["rows"] == 4
    assert agg_a["bytes"] == 1001 + 1002 + 2003 + 2004
    assert _file_rows(db_a) == _file_rows(db_b)

    # Per-chunk row counts agree with the manifest entries.
    for line in active_entries(_manifest_lines(control)):
        assert len(collect_chunk_rows(db_a, line["source"], line["chunk_path"])) == 2
        assert len(collect_chunk_rows(db_b, line["source"], line["chunk_path"])) == 2

    # Pulling a second time changes nothing at all.
    before_a = _file_rows(db_a)
    pull_a2 = pull_shards_local(control, db_a)
    assert pull_a2["mode"] == "merge"
    assert pull_a2["rows_applied"] == 0
    assert pull_a2["applied_shards"] == []
    assert _file_rows(db_a) == before_a


# --------------------------------------------------------------------------
# 2. Merge into an existing catalog leaves untouched rows alone
# --------------------------------------------------------------------------


def test_pull_merges_into_existing_catalog_and_leaves_untouched_rows_alone(
    tmp_path: Path,
) -> None:
    control = tmp_path / "control"
    db_a = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001},
    )
    db_b = _build_db(
        tmp_path / "b.db",
        tmp_path / "lib-b",
        "2005",
        {"2005-02/2005-02-03_c.raf": 2003},
    )
    push_chunks_local(db_a, control)
    # Machine B's own row details before it pulls A's shard.
    conn = connect(db_b)
    try:
        before = dict(
            conn.execute(
                "SELECT id, source, relative_path, size_bytes, updated_at, created_at "
                "FROM files WHERE relative_path LIKE '2005/%'"
            ).fetchone()
        )
        runs_before = conn.execute("SELECT COUNT(*) FROM scan_runs").fetchone()[0]
    finally:
        conn.close()

    result = pull_shards_local(control, db_b)
    assert result["mode"] == "merge"
    assert len(result["applied_shards"]) == 1
    assert result["rows_applied"] == 1

    conn = connect(db_b)
    try:
        after = dict(
            conn.execute(
                "SELECT id, source, relative_path, size_bytes, updated_at, created_at "
                "FROM files WHERE relative_path LIKE '2005/%'"
            ).fetchone()
        )
        paths = [
            row[0]
            for row in conn.execute(
                "SELECT relative_path FROM files ORDER BY relative_path"
            ).fetchall()
        ]
        runs_after = conn.execute("SELECT COUNT(*) FROM scan_runs").fetchone()[0]
    finally:
        conn.close()
    # The untouched row kept its row id, values and timestamps.
    assert after == before
    assert paths == ["2004/2004-01/2004-01-01_a.jpg", "2005/2005-02/2005-02-03_c.raf"]
    # Pull only added the shard bookkeeping run, never touched the existing run.
    assert runs_after == runs_before + 1


# --------------------------------------------------------------------------
# 3. Precedence on a re-scanned chunk: newer scan wins, user fix always wins
# --------------------------------------------------------------------------


def test_rescanned_chunk_newer_scan_wins_and_user_fix_still_wins(tmp_path: Path) -> None:
    control = tmp_path / "control"
    base = tmp_path / "lib-a"
    db_a = tmp_path / "a.db"
    _build_db(
        db_a,
        base,
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001, "2004-01/2004-01-02_b.jpg": 1002},
    )
    apply_frame_correction(
        db_a,
        frame="2004/2004-01/2004-01-02_b.jpg",
        corrected_dt="2004-01-02 06:44:45",
        source=SOURCE,
    )
    first = push_chunks_local(db_a, control)
    first_entry = first["results"][0]["shard"]
    assert first_entry["supersedes"] is None

    db_b = tmp_path / "b.db"
    pull_shards_local(control, db_b)
    rows_b = {
        (r["source"], r["relative_path"]): r for r in _file_rows(db_b)
    }
    assert rows_b[(SOURCE, "2004/2004-01/2004-01-01_a.jpg")]["size_bytes"] == 1001
    assert rows_b[(SOURCE, "2004/2004-01/2004-01-02_b.jpg")]["corrected_source"] == (
        "user-frame"
    )

    # Re-scan the same chunk after the file changed size, then re-push.
    (base / SOURCE / "2004" / "2004-01" / "2004-01-01_a.jpg").write_bytes(b"y" * 5000)
    conn = connect(db_a)
    try:
        conn.execute(
            "DELETE FROM scan_chunks WHERE source = ? AND chunk_path = '2004'",
            (SOURCE,),
        )
        conn.commit()
    finally:
        conn.close()
    time.sleep(0.02)
    rescan = scan_local(base / SOURCE, db_a, source=SOURCE)
    assert rescan["chunks_completed"] == 1
    second = push_shard_from_db_local(
        db_a, control, source=SOURCE, chunk_path="2004"
    )
    assert second["status"] == "pushed"
    second_entry = second["shard"]
    assert second_entry["supersedes"] == first_entry["shard_id"]
    assert second_entry["sha256"] != first_entry["sha256"]

    lines = _manifest_lines(control)
    assert len(lines) == 2  # append-only: the old line stays
    assert lines[0]["shard_id"] == first_entry["shard_id"]
    assert active_entries(lines)[0]["shard_id"] == second_entry["shard_id"]

    pull_b = pull_shards_local(control, db_b)
    assert pull_b["rows_applied"] == 2
    rows_b = {
        (r["source"], r["relative_path"]): r for r in _file_rows(db_b)
    }
    # Newer scan run wins for scan-derived fields.
    assert rows_b[(SOURCE, "2004/2004-01/2004-01-01_a.jpg")]["size_bytes"] == 5000
    # User date fix from the earlier scan still wins.
    fixed = rows_b[(SOURCE, "2004/2004-01/2004-01-02_b.jpg")]
    assert fixed["corrected_source"] == "user-frame"
    assert fixed["corrected_dt"] == "2004-01-02T06:44:45"


# --------------------------------------------------------------------------
# 4. Corrupt / mismatched payloads are refused with a clear error
# --------------------------------------------------------------------------


def test_bad_checksum_or_row_count_is_refused(tmp_path: Path) -> None:
    control = tmp_path / "control"
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001},
    )
    rows = collect_chunk_rows(db, SOURCE, "2004")
    payload = tmp_path / "payload.jsonl.gz"
    entry = build_shard_payload(
        rows,
        payload,
        source=SOURCE,
        chunk_path="2004",
        scan_run_id="host:1",
    )
    assert entry["rows"] == 1

    # Wrong checksum in the manifest line.
    bad_sha = {**entry, "sha256": "0" * 64, "shard_id": "0" * 64}
    with pytest.raises(ShardMismatchError, match="checksum mismatch"):
        push_prepared_shard_local(payload, bad_sha, control)
    assert _manifest_lines(control) == []

    # Wrong row count in the manifest line.
    bad_rows = {**entry, "rows": entry["rows"] + 1}
    with pytest.raises(ShardMismatchError, match="row count"):
        push_prepared_shard_local(payload, bad_rows, control)
    assert _manifest_lines(control) == []

    # Wrong byte total in the manifest line.
    bad_bytes = {**entry, "bytes": entry["bytes"] + 1}
    with pytest.raises(ShardMismatchError, match="byte total"):
        push_prepared_shard_local(payload, bad_bytes, control)
    assert _manifest_lines(control) == []

    # Tampered payload after the manifest line was computed.
    tampered = tmp_path / "tampered.jsonl.gz"
    tampered.write_bytes(payload.read_bytes() + b"x")
    with pytest.raises(ShardMismatchError, match="checksum mismatch"):
        push_prepared_shard_local(tampered, entry, control)
    assert _manifest_lines(control) == []

    # A row outside the declared chunk is refused.
    other = tmp_path / "other.jsonl.gz"
    wrong_chunk = {**collect_chunk_rows(db, SOURCE, "2004")[0], "relative_path": "2005/x.jpg"}
    with pytest.raises(ShardMismatchError, match="does not belong"):
        build_shard_payload(
            [wrong_chunk],
            other,
            source=SOURCE,
            chunk_path="2004",
            scan_run_id="host:1",
        )

    # A good push works, and a conflicting payload for the same scan run is refused.
    ok = push_prepared_shard_local(payload, entry, control)
    assert ok["status"] == "pushed"
    conflict = {**entry, "shard_id": "f" * 64, "sha256": "f" * 64}
    with pytest.raises(ShardMismatchError):
        push_prepared_shard_local(payload, conflict, control)
    assert len(_manifest_lines(control)) == 1

    # A corrupted stored shard fails status --verify and pull loudly.
    stored = control / SHARD_STORE_DIRNAME / entry["path"]
    stored.write_bytes(stored.read_bytes() + b"x")
    with pytest.raises(ShardMismatchError, match="checksum mismatch"):
        shard_status_local(control, verify=True)
    with pytest.raises(ShardMismatchError, match="checksum mismatch"):
        pull_shards_local(control, tmp_path / "fresh.db")


# --------------------------------------------------------------------------
# 5. Kill / rebuild: delete the DB, rebuild from shards alone, same totals
# --------------------------------------------------------------------------


def test_kill_and_rebuild_from_shards_gives_identical_aggregates(tmp_path: Path) -> None:
    control = tmp_path / "control"
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {
            "2004-01/2004-01-01_a.jpg": 1001,
            "2004-01/2004-01-02_b.raf": 1002,
            "2004-01/2004-01-03_c.mov": 1003,
        },
    )
    apply_frame_correction(
        db,
        frame="2004/2004-01/2004-01-02_b.raf",
        corrected_dt="2004-01-02 06:44:45",
        source=SOURCE,
    )
    push_chunks_local(db, control)
    before = _aggregates(db)
    before_rows = _file_rows(db)

    # Kill the local catalog and its local shard cache/state.
    db.unlink()
    Path(str(db) + ".shards.json").unlink(missing_ok=True)
    cache = shards.default_cache_dir(db)
    if cache.exists():
        shutil.rmtree(cache)
    assert not db.exists()

    result = rebuild_from_store_local(control, db)
    assert result["mode"] == "rebuild"
    assert result["verified"] is True
    assert result["counts"] == {
        "rows": before["rows"],
        "chunks": 1,
        "bytes": before["bytes"],
    }
    after = _aggregates(db)
    assert after == before
    assert _file_rows(db) == before_rows
    assert catalog_status(db)["schema_version"] == SCHEMA_VERSION

    # Rebuilding over an existing non-empty catalog is refused unless forced.
    with pytest.raises(ShardError, match="refusing to rebuild"):
        rebuild_from_store_local(control, db)
    forced = rebuild_from_store_local(control, db, force=True)
    assert forced["verified"] is True
    assert _aggregates(db) == before


# --------------------------------------------------------------------------
# 6. Overlapping chunks do not double-count; manifest totals stay canonical
# --------------------------------------------------------------------------


def test_overlapping_chunks_merge_without_double_counting(tmp_path: Path) -> None:
    control = tmp_path / "control"
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {
            "2004-01/2004-01-01_a.jpg": 1001,
            "2004-02/2004-02-01_b.jpg": 1002,
        },
    )
    # Publish the top-level chunk, then a month chunk that overlaps it.
    push_shard_from_db_local(db, control, source=SOURCE, chunk_path="2004")
    top = _manifest_lines(control)[0]
    push_shard_from_db_local(
        db,
        control,
        source=SOURCE,
        chunk_path="2004/2004-01",
        scan_run_id="host:2",
    )
    lines = _manifest_lines(control)
    assert len(lines) == 2
    assert lines[1]["chunk_path"] == "2004/2004-01"
    # Different chunk key: no supersedes link, both remain active.
    assert lines[1]["supersedes"] is None
    assert len(active_entries(lines)) == 2
    assert active_entries(lines)[0]["shard_id"] == top["shard_id"]

    target = tmp_path / "merged.db"
    result = pull_shards_local(control, target)
    assert result["manifest"]["rows"] == 2  # not 3: the overlap row counted once
    assert result["manifest"]["entry_rows"] == 3
    assert result["manifest"]["overlap_rows"] == 1
    assert result["counts"]["rows"] == 2
    assert result["counts"]["chunks"] == 2
    assert result["db_totals"]["rows"] == 2
    assert _aggregates(target)["bytes"] == 1001 + 1002


# --------------------------------------------------------------------------
# 7. Schema mismatch is refused loudly, never migrated silently
# --------------------------------------------------------------------------


def test_schema_mismatch_is_refused_loudly(tmp_path: Path) -> None:
    control = tmp_path / "control"
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001},
    )
    push_chunks_local(db, control)

    # Forge a shard line claiming an older schema version than this code.
    assert shard_status_local(control)["schema_version"] == SCHEMA_VERSION

    manifest = manifest_path_local(control)
    original = manifest.read_text()
    entries = [json.loads(line) for line in original.splitlines()]
    entries[0]["schema_version"] = 2
    manifest.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    with pytest.raises(ShardSchemaError) as excinfo:
        pull_shards_local(control, tmp_path / "fresh.db")
    message = str(excinfo.value)
    assert "version 2" in message and f"version {SCHEMA_VERSION}" in message
    assert "Refusing" in message
    assert not (tmp_path / "fresh.db").exists()

    with pytest.raises(ShardSchemaError):
        shard_status_local(control)
    with pytest.raises(ShardSchemaError):
        rebuild_from_store_local(control, tmp_path / "fresh.db")

    # A pushed entry built for a different schema version is refused too.
    rows = collect_chunk_rows(db, SOURCE, "2004")
    payload = tmp_path / "payload.jsonl.gz"
    entry = build_shard_payload(
        rows, payload, source=SOURCE, chunk_path="2004", scan_run_id="host:3"
    )
    with pytest.raises(ShardSchemaError, match="Refusing"):
        shards.verify_shard_payload(payload, {**entry, "schema_version": 2})


# --------------------------------------------------------------------------
# 8. CLI: push / status / pull / rebuild
# --------------------------------------------------------------------------


def test_cli_shards_push_status_pull_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    control = tmp_path / "control"
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001, "2004-01/2004-01-02_b.jpg": 1002},
    )
    monkeypatch.setattr(
        cli, "load_config", lambda: UserConfig(catalog_path=str(db))
    )

    assert (
        cli.main(
            [
                "catalog",
                "shards",
                "push",
                "--db",
                str(db),
                "--source",
                SOURCE,
                "--chunk",
                "2004",
                "--root",
                str(control),
                "--json",
            ]
        )
        == 0
    )
    pushed = json.loads(capsys.readouterr().out)
    assert pushed["pushed"] == 1 and pushed["verified"] is True
    shard = pushed["results"][0]["shard"]
    assert shard["source"] == SOURCE and shard["chunk_path"] == "2004"
    assert shard["rows"] == 2

    # Same chunk again: quiet no-op.
    assert (
        cli.main(
            [
                "catalog",
                "shards",
                "push",
                "--db",
                str(db),
                "--source",
                SOURCE,
                "--chunk",
                "2004",
                "--root",
                str(control),
                "--json",
            ]
        )
        == 0
    )
    again = json.loads(capsys.readouterr().out)
    assert again["pushed"] == 0 and again["noop"] == 1

    assert (
        cli.main(
            ["catalog", "shards", "status", "--root", str(control), "--verify", "--json"]
        )
        == 0
    )
    status = json.loads(capsys.readouterr().out)
    assert status["chunks"] == 1 and status["rows"] == 2
    assert status["verified"] is True

    target = tmp_path / "target.db"
    assert (
        cli.main(
            [
                "catalog",
                "shards",
                "pull",
                "--db",
                str(target),
                "--root",
                str(control),
                "--json",
            ]
        )
        == 0
    )
    pulled = json.loads(capsys.readouterr().out)
    assert pulled["mode"] == "rebuild"  # empty target starts from shards
    assert pulled["counts"]["rows"] == 2
    assert _aggregates(target) == _aggregates(db)

    assert (
        cli.main(
            [
                "catalog",
                "shards",
                "rebuild",
                "--db",
                str(target),
                "--root",
                str(control),
                "--force",
                "--json",
            ]
        )
        == 0
    )
    rebuilt = json.loads(capsys.readouterr().out)
    assert rebuilt["mode"] == "rebuild"
    assert _aggregates(target) == _aggregates(db)

    # Human output prints a compact summary.
    assert (
        cli.main(
            ["catalog", "shards", "status", "--root", str(control)]
        )
        == 0
    )
    human = capsys.readouterr().out
    assert "shards:" in human and "rows:" in human


# --------------------------------------------------------------------------
# 9. Remote transport against a local stand-in NAS (fake ssh/rsync)
# --------------------------------------------------------------------------


def test_remote_push_and_pull_use_ssh_rsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _build_db(
        tmp_path / "a.db",
        tmp_path / "lib-a",
        "2004",
        {"2004-01/2004-01-01_a.jpg": 1001},
    )
    host = "nas-test"
    remote_root = "/volume1/Photo Archive/domestic-soul-sniper/catalog"
    nas = tmp_path / "nas"
    calls: list[tuple[str, ...]] = []

    def localize(raw: str) -> Path:
        assert raw.startswith(remote_root), raw
        return nas / raw[len(remote_root):].lstrip("/")

    def fake_ssh(
        h: str,
        cmd: str,
        *,
        check: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(("ssh", h, cmd))
        if "cat >> " in cmd:
            match = re.search(r"cat >> (.+)$", cmd)
            assert match, cmd
            manifest_local = localize(shlex.split(match.group(1))[0])
            manifest_local.parent.mkdir(parents=True, exist_ok=True)
            needle = shlex.split(cmd[cmd.index("grep -Fq "):])[1] if "grep -Fq " in cmd else ""
            if needle and manifest_local.is_file() and needle in manifest_local.read_text():
                return subprocess.CompletedProcess(cmd, 3, "", "")
            assert input_text is not None
            with open(manifest_local, "a", encoding="utf-8") as handle:
                handle.write(input_text)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd.startswith("mkdir -p "):
            path = shlex.split(cmd)[2]
            localize(path).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd.startswith("test -f "):
            path = shlex.split(cmd)[2]
            return subprocess.CompletedProcess(
                cmd, 0 if localize(path).is_file() else 1, "", ""
            )
        if cmd.startswith("cat "):
            path = shlex.split(cmd)[1]
            return subprocess.CompletedProcess(cmd, 0, localize(path).read_text(), "")
        raise AssertionError(f"unexpected remote command: {cmd}")

    def fake_rsync(src: str, dest: str) -> None:
        calls.append(("rsync", src, dest))
        if src.startswith(f"{host}:"):
            source_path = localize(src.split(":", 1)[1])
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, dest)
        else:
            assert dest.startswith(f"{host}:")
            dest_path = localize(dest.split(":", 1)[1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest_path)

    monkeypatch.setattr(snapshot, "_ssh_run", fake_ssh)
    monkeypatch.setattr(snapshot, "_rsync", fake_rsync)

    pushed = shards.push_chunks_remote(db, host, remote_root)
    assert pushed["pushed"] == 1 and pushed["remote"] is True
    manifest_local = nas / "shard-store" / "manifest.jsonl"
    assert manifest_local.is_file()
    entry = json.loads(manifest_local.read_text().splitlines()[0])
    assert entry["source"] == SOURCE and entry["rows"] == 1

    # Idempotent re-push over SSH is a no-op.
    again = shards.push_chunks_remote(db, host, remote_root)
    assert again["pushed"] == 0 and again["noop"] == 1
    assert len(manifest_local.read_text().splitlines()) == 1

    target = tmp_path / "remote-restored.db"
    pulled = shards.pull_shards_remote(host, remote_root, target)
    assert pulled["mode"] == "rebuild"
    assert pulled["counts"]["rows"] == 1
    assert _aggregates(target)["bytes"] == 1001
    assert any(call[0] == "rsync" for call in calls)


# --------------------------------------------------------------------------
# GSD-345: a reclaim tombstone travels in the shards and stays sticky
# --------------------------------------------------------------------------


def test_shard_push_and_pull_carry_a_reclaim_tombstone(tmp_path: Path) -> None:
    control = tmp_path / "control"
    rel = "2004/2004-03/2004-03-01_a.jpg"
    db_a = _build_db(tmp_path / "a.db", tmp_path / "lib-a", "2004", {"2004-03/2004-03-01_a.jpg": 1000})
    db_b = _build_db(tmp_path / "b.db", tmp_path / "lib-b", "2004", {"2004-03/2004-03-01_a.jpg": 1000})
    push_chunks_local(db_a, control)
    pull_shards_local(control, db_b)

    conn = connect(db_a)
    try:
        conn.execute(
            "UPDATE files SET gone_at = ?, gone_reason = ? WHERE relative_path = ?",
            ("2026-12-30T20:00:00Z", "2014-03-manifest", rel),
        )
        conn.commit()
    finally:
        conn.close()

    pushed = push_shard_from_db_local(
        db_a, control, source=SOURCE, chunk_path="2004", scan_run_id="reclaim-2014-03"
    )
    assert pushed["shard"]["supersedes"], "the tombstoned chunk gets a new shard"
    pull_shards_local(control, db_b)

    conn = connect(db_b)
    try:
        row = conn.execute(
            "SELECT gone_at, gone_reason FROM files WHERE relative_path = ?", (rel,)
        ).fetchone()
    finally:
        conn.close()
    assert (row["gone_at"], row["gone_reason"]) == ("2026-12-30T20:00:00Z", "2014-03-manifest")
