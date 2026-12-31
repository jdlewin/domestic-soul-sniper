"""Immutable catalog snapshots for backup and restore across machines (GSD-296).

A snapshot is a directory written once and never modified:

``manifest.json``
    Small summary: format tag, schema version, app version, created timestamp,
    row counts, per-extension totals, month-aggregate digests and the sha256 of
    every other file in the snapshot.
``catalog.sqlite.gz``
    Gzipped SQLite backup of the catalog at snapshot time.
``files.jsonl.gz``
    Gzipped JSONL export of every ``files`` row.
``shards/<source>/<folder>.jsonl.gz``
    One small shard per ``(source, folder)`` key.  This is the authoritative
    input for a restore.

Merge protocol (``shard-merge-v1``)
-----------------------------------
The catalog database is always *derived* from per-folder shard files keyed by
``(source, chunk_path)`` where ``chunk_path`` is the file's parent folder
(``"."`` for files directly in the share root).  Two SQLite files are never
hand-merged.  When shards from more than one machine describe the same
``(source, relative_path)`` row, :func:`merge_file_rows` applies explicit
field-update rules:

* scan-derived fields (path, size, mtime, folder/filename date inputs, ...)
  come from the most recently updated scan row;
* user date fixes (``corrected_source`` in ``user-uniform`` / ``user-frame``)
  always win over scan-derived dates; if two user fixes collide, the most
  recently updated one wins;
* enrichment fields (``sha256``, ``hashed_at``, ``session_ref``,
  ``last_scan_run_id``) keep the latest non-null value.

Restore refuses a snapshot whose manifest ``schema_version`` does not match
the running code's :data:`catalog.SCHEMA_VERSION` — for example a version 2
snapshot on version 3 code — instead of loading it quietly.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__
from .catalog import (
    SCHEMA_VERSION,
    CatalogError,
    CatalogSchemaError,
    _counts,
    _inspect,
    catalog_months,
    catalog_months_by_date,
    connect,
    init_catalog,
)
from .config import UserConfig, load_config
from .dates import USER_SOURCES

SNAPSHOT_FORMAT = "domestic-soul-sniper-snapshot"
SNAPSHOT_FORMAT_VERSION = 1
MERGE_PROTOCOL = "shard-merge-v1"

MANIFEST_NAME = "manifest.json"
FILES_BLOB = "files.jsonl.gz"
CATALOG_BLOB = "catalog.sqlite.gz"
SHARDS_DIR = "shards"

#: Every ``files`` column except the autoincrement ``id``, in schema order.
FILES_COLUMNS = (
    "source",
    "relative_path",
    "folder",
    "filename",
    "extension",
    "container",
    "frame_class",
    "is_stub",
    "size_bytes",
    "mtime",
    "folder_year",
    "folder_month",
    "folder_year_month",
    "folder_dt",
    "folder_dt_raw",
    "filename_dt",
    "filename_dt_raw",
    "exif_dt",
    "exif_dt_raw",
    "corrected_dt",
    "corrected_source",
    "confidence",
    "sha256",
    "hashed_at",
    "session_ref",
    "last_scan_run_id",
    "created_at",
    "updated_at",
    "date_confidence_label",
    "cull_state",
    "cull_marked_at",
    "cull_mark_source",
    "sharpness",
    "sharpness_at",
    "sharpness_backend",
    "dupe_action",
    "dupe_marked_at",
    "gone_at",
    "gone_reason",
)

#: Tables copied from the verified SQLite backup (bookkeeping only; the
#: ``files`` table is always rebuilt from shards).
BOOKKEEPING_TABLES = ("scan_runs", "scan_chunks")

_SSH_OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
)

_RSYNC_SSH = "ssh " + " ".join(_SSH_OPTIONS)


class SnapshotError(Exception):
    """A snapshot could not be created, verified, pushed, pulled or restored."""


class SnapshotSchemaError(SnapshotError):
    """The snapshot's schema version does not match this code's schema version."""


class SnapshotMismatchError(SnapshotError):
    """Checksums, row counts or aggregates disagree with the manifest."""


def default_snapshot_dir(cfg: UserConfig | None = None) -> Path:
    cfg = cfg or load_config() or UserConfig()
    return Path(cfg.snapshot_dir).expanduser()


def default_remote_root(cfg: UserConfig | None = None) -> str:
    cfg = cfg or load_config() or UserConfig()
    return cfg.snapshot_remote_root


def resolve_host(host: str | None = None) -> str:
    if host:
        return host
    cfg = load_config() or UserConfig()
    return cfg.nas_host


def new_snapshot_id(now: datetime | None = None) -> str:
    moment = now or datetime.now(UTC)
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_sha256(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_jsonl_gz(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        for row in rows
    ]
    path.write_bytes(gzip.compress("".join(lines).encode("utf-8"), mtime=0))
    return len(lines)


def _read_jsonl_gz(path: Path) -> list[dict[str, Any]]:
    try:
        raw = gzip.decompress(path.read_bytes()).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        raise SnapshotMismatchError(f"cannot read {path.name}: {exc}") from exc
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise SnapshotMismatchError(
                f"bad JSON line {number} in {path.name}: {exc}"
            ) from exc
    return rows


def shard_key(row: dict[str, Any]) -> tuple[str, str]:
    """Shard key for one file row: ``(source, folder path)``."""
    folder = str(row.get("folder") or ".").strip("/") or "."
    return str(row["source"]), folder


def shard_relpath(source: str, chunk_path: str) -> str:
    """Relative path of a shard file inside a snapshot directory."""
    src = quote(source, safe="") or "_"
    if chunk_path in ("", "."):
        return f"{SHARDS_DIR}/{src}/root.jsonl.gz"
    parts = [quote(part, safe="") for part in Path(chunk_path).parts if part not in ("", ".")]
    return f"{SHARDS_DIR}/{src}/" + "/".join(parts) + ".jsonl.gz"


def _per_extension(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(lower(extension), ''), '(none)') AS ext,
               COUNT(*) AS files,
               COALESCE(SUM(COALESCE(size_bytes, 0)), 0) AS bytes
        FROM files
        GROUP BY ext
        ORDER BY ext
        """
    ).fetchall()
    return {
        row["ext"]: {"files": int(row["files"]), "bytes": int(row["bytes"])}
        for row in rows
    }


def _month_aggregates(db_path: str | Path) -> dict[str, Any]:
    by_folder = catalog_months(db_path)["months"]
    by_date = catalog_months_by_date(db_path)
    return {
        "folder_months": len(by_folder),
        "folder_months_sha256": _canonical_sha256(by_folder),
        "by_date_months": len(by_date["months"]),
        "by_date_sha256": _canonical_sha256(by_date["months"]),
        "undated": int(by_date["undated"]),
    }


def _read_file_rows(db_path: Path) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"SELECT {', '.join(FILES_COLUMNS)} FROM files ORDER BY source, relative_path"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _gzip_sqlite_backup(db_path: Path, dest: Path) -> None:
    """Write a consistent gzipped SQLite backup (safe with WAL)."""
    with tempfile.TemporaryDirectory(prefix="dss-snapshot-") as tmpdir:
        backup_path = Path(tmpdir) / "catalog.sqlite"
        source = sqlite3.connect(str(db_path))
        target = sqlite3.connect(str(backup_path))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        dest.write_bytes(gzip.compress(backup_path.read_bytes(), mtime=0))


def create_snapshot(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    snapshot_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write a complete snapshot directory.  Never overwrites an existing one."""
    db_file = Path(db_path).expanduser()
    try:
        _, version, _ = _inspect(db_file)
    except CatalogSchemaError as exc:
        raise SnapshotSchemaError(str(exc)) from exc
    if version is None:
        raise CatalogError(f"catalog not initialized: {db_file} (run `photo catalog init`)")
    if version != SCHEMA_VERSION:
        raise SnapshotSchemaError(
            f"catalog {db_file} is schema version {version}; snapshotting needs "
            f"version {SCHEMA_VERSION}. Run `photo catalog init` to migrate it first."
        )

    snap_id = snapshot_id or new_snapshot_id(now)
    created_at = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    dest = Path(out_dir).expanduser()
    if dest.exists() and any(dest.iterdir()):
        raise SnapshotError(f"snapshot directory already exists (immutable): {dest}")
    dest.mkdir(parents=True, exist_ok=True)

    rows = _read_file_rows(db_file)

    # One shard per (source, folder path), as the merge protocol requires.
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(shard_key(row), []).append(row)

    shard_manifest: list[dict[str, Any]] = []
    for (source, chunk_path) in sorted(groups):
        shard_rows = groups[(source, chunk_path)]
        rel = shard_relpath(source, chunk_path)
        count = _write_jsonl_gz(dest / rel, shard_rows)
        shard_manifest.append(
            {
                "source": source,
                "chunk_path": chunk_path,
                "path": rel,
                "rows": count,
                "sha256": _sha256_file(dest / rel),
            }
        )

    files_rows = _write_jsonl_gz(dest / FILES_BLOB, rows)

    _gzip_sqlite_backup(db_file, dest / CATALOG_BLOB)

    conn = connect(db_file)
    try:
        counts = _counts(conn)
        per_extension = _per_extension(conn)
    finally:
        conn.close()
    month_aggregates = _month_aggregates(db_file)

    blobs = {
        FILES_BLOB: _sha256_file(dest / FILES_BLOB),
        CATALOG_BLOB: _sha256_file(dest / CATALOG_BLOB),
    }
    for shard in shard_manifest:
        blobs[shard["path"]] = shard["sha256"]
    for path in [CATALOG_BLOB, FILES_BLOB]:
        if path not in blobs:
            raise SnapshotMismatchError(f"missing blob {path}")

    manifest: dict[str, Any] = {
        "format": SNAPSHOT_FORMAT,
        "format_version": SNAPSHOT_FORMAT_VERSION,
        "snapshot_id": snap_id,
        "created_at": created_at,
        "schema_version": SCHEMA_VERSION,
        "app_version": __version__,
        "merge_protocol": MERGE_PROTOCOL,
        "source_db": str(db_file),
        "counts": counts,
        "per_extension": per_extension,
        "month_aggregates": month_aggregates,
        "files": {"path": FILES_BLOB, "rows": files_rows, "sha256": blobs[FILES_BLOB]},
        "catalog_backup": {
            "path": CATALOG_BLOB,
            "sha256": blobs[CATALOG_BLOB],
        },
        "shards": shard_manifest,
        "blobs": blobs,
    }
    (dest / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    return {
        "snapshot_id": snap_id,
        "path": str(dest),
        "schema_version": SCHEMA_VERSION,
        "counts": counts,
        "per_extension": per_extension,
        "month_aggregates": month_aggregates,
        "shards": len(shard_manifest),
        "blobs": len(blobs),
    }


def load_manifest(snapshot_dir: str | Path) -> dict[str, Any]:
    path = Path(snapshot_dir).expanduser() / MANIFEST_NAME
    if not path.is_file():
        raise SnapshotError(f"not a snapshot directory (no {MANIFEST_NAME}): {path.parent}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SnapshotError(f"bad snapshot manifest {path}: {exc}") from exc
    if manifest.get("format") != SNAPSHOT_FORMAT:
        raise SnapshotError(f"unexpected snapshot format in {path}: {manifest.get('format')!r}")
    return manifest


def verify_snapshot(snapshot_dir: str | Path) -> dict[str, Any]:
    """Verify schema version, blob checksums, row counts and totals."""
    snap = Path(snapshot_dir).expanduser()
    manifest = load_manifest(snap)

    version = manifest.get("schema_version")
    if version != SCHEMA_VERSION:
        raise SnapshotSchemaError(
            f"snapshot {manifest.get('snapshot_id', snap.name)} has schema version "
            f"{version}, but this code supports version {SCHEMA_VERSION}. Refusing to "
            "restore an incompatible snapshot; rebuild it with matching code or "
            "migrate the source catalog first."
        )
    if manifest.get("format_version") != SNAPSHOT_FORMAT_VERSION:
        raise SnapshotError(
            f"unsupported snapshot format version {manifest.get('format_version')!r}"
        )

    blobs = manifest.get("blobs") or {}
    for rel, expected in blobs.items():
        blob_path = snap / rel
        if not blob_path.is_file():
            raise SnapshotMismatchError(f"missing snapshot blob: {rel}")
        actual = _sha256_file(blob_path)
        if actual != expected:
            raise SnapshotMismatchError(
                f"checksum mismatch for {rel}: manifest {expected[:12]}…, file {actual[:12]}…"
            )

    files_info = manifest.get("files") or {}
    files_path = snap / str(files_info.get("path", FILES_BLOB))
    if files_path.name not in blobs:
        raise SnapshotMismatchError("files blob missing from manifest checksums")
    file_rows = _read_jsonl_gz(files_path)
    if len(file_rows) != files_info.get("rows"):
        raise SnapshotMismatchError(
            f"files row count {len(file_rows)} != manifest {files_info.get('rows')}"
        )
    if len(file_rows) != int(manifest["counts"]["files"]):
        raise SnapshotMismatchError(
            f"files row count {len(file_rows)} != manifest counts.files "
            f"{manifest['counts']['files']}"
        )

    shard_total = 0
    for shard in manifest.get("shards") or []:
        shard_path = snap / shard["path"]
        rows = _read_jsonl_gz(shard_path)
        if len(rows) != int(shard["rows"]):
            raise SnapshotMismatchError(
                f"shard {shard['path']} row count {len(rows)} != manifest {shard['rows']}"
            )
        shard_total += len(rows)
    if shard_total != len(file_rows):
        raise SnapshotMismatchError(
            f"shard rows total {shard_total} != files rows {len(file_rows)}"
        )

    # Recompute totals from the exported rows so a hand-edited manifest count
    # cannot slip through even when the blob checksums still match.
    recomputed_ext: dict[str, dict[str, int]] = {}
    for row in file_rows:
        ext = (str(row.get("extension") or "").strip().lower()) or "(none)"
        bucket = recomputed_ext.setdefault(ext, {"files": 0, "bytes": 0})
        bucket["files"] += 1
        bucket["bytes"] += int(row.get("size_bytes") or 0)
    if recomputed_ext != manifest.get("per_extension"):
        raise SnapshotMismatchError("per-extension totals do not match the manifest")
    return manifest


def _is_user_correction(row: dict[str, Any]) -> bool:
    return row.get("corrected_source") in USER_SOURCES and bool(row.get("corrected_dt"))


def _row_rank(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("updated_at") or ""), str(row.get("corrected_dt") or ""))


def _merge_pair(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    first, second = sorted((left, right), key=_row_rank)
    newer, older = second, first
    merged = dict(newer)

    # Enrichment fields: keep the latest non-null value.
    for field in ("sha256", "hashed_at", "session_ref", "last_scan_run_id"):
        if merged.get(field) is None and older.get(field) is not None:
            merged[field] = older[field]

    # User date fixes always beat scan-derived dates.
    users = [row for row in (left, right) if _is_user_correction(row)]
    if users:
        winner = max(users, key=_row_rank)
        for field in ("corrected_dt", "corrected_source", "confidence", "date_confidence_label"):
            merged[field] = winner.get(field)

    # Cull marks: the row with the newer cull_marked_at wins, even when the
    # newer row is a clear (cull_state NULL).  A row that was never marked has
    # no stamp and cannot beat a stamped one.
    marked = [row for row in (left, right) if row.get("cull_marked_at")]
    if marked:
        winner = max(marked, key=lambda row: str(row.get("cull_marked_at")))
        for field in ("cull_state", "cull_marked_at", "cull_mark_source"):
            merged[field] = winner.get(field)
    else:
        for field in ("cull_state", "cull_marked_at", "cull_mark_source"):
            merged[field] = None

    # Duplicate verdicts (GSD-346): same newest-stamp rule as cull marks.
    duped = [row for row in (left, right) if row.get("dupe_marked_at")]
    if duped:
        winner = max(duped, key=lambda row: str(row.get("dupe_marked_at")))
        merged["dupe_action"] = winner.get("dupe_action")
        merged["dupe_marked_at"] = winner.get("dupe_marked_at")
    else:
        merged["dupe_action"] = None
        merged["dupe_marked_at"] = None

    # Reclaim tombstones (GSD-345): sticky.  Once an approved delete marks a
    # row gone, no replica can bring it back; the earliest stamp wins so the
    # original delete time and manifest stay on the record.
    gone = [row for row in (left, right) if row.get("gone_at")]
    if gone:
        winner = min(gone, key=lambda row: str(row.get("gone_at")))
        merged["gone_at"] = winner.get("gone_at")
        merged["gone_reason"] = winner.get("gone_reason")
    else:
        merged["gone_at"] = None
        merged["gone_reason"] = None

    # Machine sharpness hints: the newest scored row wins; a row that was
    # never scored does not clear a score from another machine.
    scored = [row for row in (left, right) if row.get("sharpness_at")]
    if scored:
        winner = max(scored, key=lambda row: str(row.get("sharpness_at")))
        for field in ("sharpness", "sharpness_at", "sharpness_backend"):
            merged[field] = winner.get(field)
    else:
        for field in ("sharpness", "sharpness_at", "sharpness_backend"):
            merged[field] = None
    return merged


def merge_file_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge shard rows by ``(source, relative_path)`` using the v1 rules."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["source"]), str(row["relative_path"]))
        incoming = dict(row)
        if key in merged:
            merged[key] = _merge_pair(merged[key], incoming)
        else:
            merged[key] = incoming
    return [merged[key] for key in sorted(merged)]


def _rows_from_shards(snap: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for shard in manifest.get("shards") or []:
        collected.extend(_read_jsonl_gz(snap / shard["path"]))
    merged = merge_file_rows(collected)
    expected = int(manifest["counts"]["files"])
    if len(merged) != expected:
        raise SnapshotMismatchError(
            f"merged shard row count {len(merged)} != manifest counts.files {expected}"
        )
    return merged


def _copy_bookkeeping(backup_path: Path, conn: sqlite3.Connection) -> None:
    backup = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    backup.row_factory = sqlite3.Row
    try:
        for table in BOOKKEEPING_TABLES:
            cols = [row[1] for row in backup.execute(f"PRAGMA table_info({table})").fetchall()]
            if not cols:
                continue
            rows = backup.execute(
                f"SELECT {', '.join(cols)} FROM {table} ORDER BY id"
            ).fetchall()
            placeholders = ", ".join("?" for _ in cols)
            conn.executemany(
                f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})",
                [tuple(row[col] for col in cols) for row in rows],
            )
    finally:
        backup.close()


def restore_snapshot(
    snapshot_dir: str | Path,
    target_db: str | Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Rebuild a local catalog from shards and verify it against the manifest."""
    snap = Path(snapshot_dir).expanduser()
    manifest = verify_snapshot(snap)

    target = Path(target_db).expanduser()
    if target.exists() and target.stat().st_size > 0 and not force:
        raise SnapshotError(
            f"refusing to overwrite existing catalog {target} (pass --force to replace it)"
        )
    target.parent.mkdir(parents=True, exist_ok=True)

    merged_rows = _rows_from_shards(snap, manifest)
    temp_db = target.with_name(f".{target.name}.restore-{os.getpid()}.tmp")
    for leftover in (temp_db, Path(f"{temp_db}-wal"), Path(f"{temp_db}-shm")):
        if leftover.exists():
            leftover.unlink()

    with tempfile.TemporaryDirectory(prefix="dss-restore-") as tmpdir:
        backup_path = Path(tmpdir) / "catalog.sqlite"
        backup_path.write_bytes(
            gzip.decompress((snap / CATALOG_BLOB).read_bytes())
        )
        try:
            init_catalog(temp_db)
            conn = connect(temp_db)
            try:
                _copy_bookkeeping(backup_path, conn)
                placeholders = ", ".join("?" for _ in FILES_COLUMNS)
                conn.executemany(
                    f"INSERT INTO files ({', '.join(FILES_COLUMNS)}) VALUES ({placeholders})",
                    [[row.get(col) for col in FILES_COLUMNS] for row in merged_rows],
                )
                conn.commit()
                counts = _counts(conn)
                per_extension = _per_extension(conn)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA journal_mode = DELETE")
            finally:
                conn.close()

            for suffix in ("-wal", "-shm"):
                stray = Path(f"{temp_db}{suffix}")
                if stray.exists():
                    stray.unlink()

            if counts != manifest["counts"]:
                raise SnapshotMismatchError(
                    f"restored counts {counts} != manifest counts {manifest['counts']}"
                )
            if per_extension != manifest["per_extension"]:
                raise SnapshotMismatchError(
                    "restored per-extension totals do not match the manifest"
                )
            aggregates = _month_aggregates(temp_db)
            if aggregates != manifest["month_aggregates"]:
                raise SnapshotMismatchError(
                    "restored month aggregates do not match the manifest"
                )
        except Exception:
            for leftover in (temp_db, Path(f"{temp_db}-wal"), Path(f"{temp_db}-shm")):
                if leftover.exists():
                    leftover.unlink()
            raise

    os.replace(temp_db, target)
    return {
        "snapshot_id": manifest.get("snapshot_id"),
        "snapshot": str(snap),
        "db": str(target),
        "schema_version": SCHEMA_VERSION,
        "counts": manifest["counts"],
        "per_extension": manifest["per_extension"],
        "month_aggregates": manifest["month_aggregates"],
        "rows_restored": len(merged_rows),
        "verified": True,
    }


#: Default wall-clock limit for one SSH command, in seconds.  Callers that
#: read big files (the dupes hash pass) pass a longer limit.
SSH_RUN_TIMEOUT = 300


def _ssh_run(
    host: str,
    remote_command: str,
    *,
    check: bool = True,
    input_text: str | None = None,
    timeout: float = SSH_RUN_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    cmd = ["ssh", *_SSH_OPTIONS, host, remote_command]
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(f"ssh to {host} failed: {type(exc).__name__}: {exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise SnapshotError(f"ssh {host} `{remote_command}` failed: {reason}")
    return proc


#: First local rsync version that understands ``-s`` (``--protect-args`` /
#: ``--secluded-args``): the remote path travels inside the rsync protocol, so
#: it must be handed over unescaped.
_RSYNC_PROTECT_ARGS_MIN = (3, 0)

#: Memoised result of :func:`_local_rsync_version` (``None`` = not probed yet).
_LOCAL_RSYNC_VERSION: tuple[int, int] | None = None


def _reset_rsync_version_cache() -> None:
    """Forget the probed local rsync version (tests swap the rsync binary)."""
    global _LOCAL_RSYNC_VERSION
    _LOCAL_RSYNC_VERSION = None


def _local_rsync_version() -> tuple[int, int]:
    """Return ``(major, minor)`` of the local ``rsync``; ``(0, 0)`` if unknown."""
    global _LOCAL_RSYNC_VERSION
    if _LOCAL_RSYNC_VERSION is not None:
        return _LOCAL_RSYNC_VERSION
    version = (0, 0)
    try:
        proc = subprocess.run(["rsync", "--version"], capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError):
        text = ""
    else:
        text = proc.stdout or ""
    match = re.search(r"version\s+(\d+)\.(\d+)", text)
    if match:
        version = (int(match.group(1)), int(match.group(2)))
    _LOCAL_RSYNC_VERSION = version
    return version


def _rsync_supports_protect_args() -> bool:
    """True when the local rsync is new enough for ``-s`` (rsync 3.0+)."""
    return _local_rsync_version() >= _RSYNC_PROTECT_ARGS_MIN


def _is_remote_spec(spec: str) -> bool:
    """True for an rsync ``host:path`` spec; local paths have no ``host:`` head."""
    head, sep, _ = spec.partition(":")
    return bool(sep) and bool(head) and "/" not in head


def _rsync_remote_spec(spec: str) -> str:
    """Escape the path part of a remote ``host:path`` spec for old rsync.

    macOS ships rsync 2.6.9, which lacks ``--protect-args`` and passes the
    remote path to the remote shell unquoted, so a space in
    ``/volume1/Photo Archive/...`` splits the remote command.  Backslash-escape
    the path; local paths (no ``host:`` prefix) are returned unchanged.

    Only call this when the local rsync is old.  Modern rsync (3.0+, e.g.
    Linux) gets ``-s`` from :func:`_rsync` and takes the path as-is: escaping
    it there arrives with literal backslashes and the transfer fails.
    """
    head, sep, tail = spec.partition(":")
    if not sep or not head or "/" in head:
        return spec
    escaped = tail.replace("\\", "\\\\").replace(" ", "\\ ")
    return f"{head}:{escaped}"


def _rsync(src: str, dest: str, *, extra: Sequence[str] = ()) -> None:
    modern = _rsync_supports_protect_args()
    flags = list(extra)
    if modern:
        if _is_remote_spec(src) or _is_remote_spec(dest):
            flags.append("-s")
        specs = [src, dest]
    else:
        specs = [_rsync_remote_spec(src), _rsync_remote_spec(dest)]
    cmd = [
        "rsync",
        "-a",
        *flags,
        "-e",
        _RSYNC_SSH,
        *specs,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(f"rsync failed: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise SnapshotError(f"rsync {src} -> {dest} failed: {reason}")


def push_snapshot_local(snapshot_dir: str | Path, control_root: str | Path) -> dict[str, Any]:
    """Copy a snapshot into a local control folder.  Immutable: no overwrite."""
    snap = Path(snapshot_dir).expanduser()
    manifest = verify_snapshot(snap)
    dest_root = Path(control_root).expanduser()
    dest = dest_root / str(manifest["snapshot_id"])
    if dest.exists():
        raise SnapshotError(f"snapshot already exists at {dest} (snapshots are immutable)")
    dest_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(snap, dest)
    verify_snapshot(dest)
    return {
        "snapshot_id": manifest["snapshot_id"],
        "path": str(dest),
        "root": str(dest_root),
        "remote": False,
        "verified": True,
    }


def push_snapshot_remote(
    snapshot_dir: str | Path,
    host: str,
    remote_root: str,
) -> dict[str, Any]:
    """Rsync a snapshot into ``host:remote_root/<snapshot_id>`` over SSH."""
    snap = Path(snapshot_dir).expanduser()
    manifest = verify_snapshot(snap)
    snapshot_id = str(manifest["snapshot_id"])
    root = remote_root.rstrip("/") or "/"
    dest = f"{root}/{snapshot_id}"
    exists = _ssh_run(host, f"test -e {shlex.quote(dest)}", check=False)
    if exists.returncode == 0:
        raise SnapshotError(f"snapshot already exists at {host}:{dest} (snapshots are immutable)")
    _ssh_run(host, f"mkdir -p {shlex.quote(root)}")
    _rsync(f"{snap}/", f"{host}:{dest}/")
    remote_manifest = json.loads(
        _ssh_run(host, f"cat {shlex.quote(dest + '/' + MANIFEST_NAME)}").stdout
    )
    if remote_manifest != manifest:
        raise SnapshotMismatchError(
            f"manifest read back from {host}:{dest} does not match the local manifest"
        )
    return {
        "snapshot_id": snapshot_id,
        "path": f"{host}:{dest}",
        "root": f"{host}:{root}",
        "remote": True,
        "verified": True,
    }


def _list_local_snapshots(control_root: Path) -> list[str]:
    if not control_root.is_dir():
        return []
    return sorted(
        child.name
        for child in control_root.iterdir()
        if child.is_dir() and (child / MANIFEST_NAME).is_file()
    )


def pull_snapshot_local(
    control_root: str | Path,
    dest_root: str | Path,
    *,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Copy one snapshot (latest by default) from a local control folder."""
    root = Path(control_root).expanduser()
    ids = _list_local_snapshots(root)
    if snapshot_id is None:
        if not ids:
            raise SnapshotError(f"no snapshots found under {root}")
        snapshot_id = ids[-1]
    src = root / snapshot_id
    if not (src / MANIFEST_NAME).is_file():
        raise SnapshotError(f"snapshot {snapshot_id} not found under {root}")
    verify_snapshot(src)
    dest = Path(dest_root).expanduser() / snapshot_id
    if dest.exists():
        verify_snapshot(dest)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        verify_snapshot(dest)
    return {
        "snapshot_id": snapshot_id,
        "path": str(dest),
        "source": str(src),
        "root": str(root),
        "remote": False,
        "available": ids,
        "verified": True,
    }


def pull_snapshot_remote(
    host: str,
    remote_root: str,
    dest_root: str | Path,
    *,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Rsync one snapshot (latest by default) from the NAS control folder."""
    root = remote_root.rstrip("/") or "/"
    listing = _ssh_run(host, f"ls -1 {shlex.quote(root)}", check=False)
    if listing.returncode != 0:
        raise SnapshotError(f"cannot list {host}:{root}: {listing.stderr.strip() or 'no snapshots'}")
    ids = sorted(
        line.strip()
        for line in listing.stdout.splitlines()
        if line.strip() and not line.strip().startswith(".")
    )
    if snapshot_id is None:
        if not ids:
            raise SnapshotError(f"no snapshots found under {host}:{root}")
        snapshot_id = ids[-1]
    src = f"{root}/{snapshot_id}"
    dest = Path(dest_root).expanduser() / snapshot_id
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _rsync(f"{host}:{src}/", f"{dest}/")
    verify_snapshot(dest)
    return {
        "snapshot_id": snapshot_id,
        "path": str(dest),
        "source": f"{host}:{src}",
        "root": f"{host}:{root}",
        "remote": True,
        "available": ids,
        "verified": True,
    }


def format_snapshot_human(result: dict[str, Any]) -> str:
    counts = result.get("counts") or {}
    lines = [
        f"snapshot: {result['snapshot_id']}",
        f"path:     {result['path']}",
    ]
    if "schema_version" in result:
        lines.append(f"schema:   v{result['schema_version']}")
    if counts:
        lines.append(
            f"counts:   files={counts.get('files', 0)} images={counts.get('images', 0)} "
            f"videos={counts.get('videos', 0)} stubs={counts.get('stubs', 0)} "
            f"bytes={counts.get('bytes', 0)}"
        )
    if "shards" in result:
        lines.append(f"shards:   {result['shards']} (keyed by source + folder)")
    if result.get("verified"):
        lines.append("verified: checksums, counts and month aggregates match the manifest")
    if result.get("root"):
        lines.append(f"root:     {result['root']}")
    return "\n".join(lines)


def format_restore_human(result: dict[str, Any]) -> str:
    counts = result.get("counts") or {}
    return "\n".join(
        [
            f"restored: {result['snapshot_id']} -> {result['db']}",
            f"schema:   v{result['schema_version']}",
            (
                f"counts:   files={counts.get('files', 0)} images={counts.get('images', 0)} "
                f"videos={counts.get('videos', 0)} stubs={counts.get('stubs', 0)} "
                f"bytes={counts.get('bytes', 0)}"
            ),
            f"rows:     {result['rows_restored']} (rebuilt from shards)",
            "verified: checksums, row counts and month aggregates match the manifest",
        ]
    )
