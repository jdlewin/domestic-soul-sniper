"""Append-only shard store on the NAS control folder (GSD-312).

GSD-296 snapshots are whole immutable copies of the catalog.  This module adds
the delta on top of them: one immutable gzipped JSONL shard per
``(source, chunk_path, scan_run)`` plus an append-only ``manifest.jsonl``.
Machine-local SQLite catalogs stay *derived* caches: they can be built, merged
or rebuilt from shards deterministically.

Control-folder layout (only this subtree is ever written)::

    <control-root>/shard-store/manifest.jsonl        # append-only, one JSON line per shard
    <control-root>/shard-store/shards/<sha256>.jsonl.gz

Manifest line fields: ``format``, ``format_version``, ``shard_id`` (the payload
sha256), ``source``, ``chunk_path``, ``scan_run_id``, ``schema_version``,
``app_version``, ``merge_protocol``, ``rows``, ``bytes``, ``sha256``, ``path``,
``created_at`` and ``supersedes`` (the previous shard id for the same
``(source, chunk_path)``, or null).  Lines are never edited or removed.

Push refuses a payload whose checksum, row count, byte total, source or chunk
does not match its manifest line.  Re-pushing an identical shard (same sha256)
is a no-op, not an error.  A manifest written by a different catalog schema
version is refused loudly; it is never migrated silently.

Merge rules are the GSD-296 ``shard-merge-v1`` rules applied by
:func:`domestic_soul_sniper.snapshot.merge_file_rows` on the natural key
``(source, relative_path)``:

* scan-derived fields (``folder``, ``filename``, ``extension``, ``container``,
  ``frame_class``, ``is_stub``, ``size_bytes``, ``mtime``, folder/filename/exif
  date inputs, non-user ``corrected_dt`` / ``corrected_source`` / ``confidence``
  / ``date_confidence_label``, ``last_scan_run_id``, ``updated_at``) come from
  the most recently updated scan row — i.e. the newer scan run wins;
* user date fixes (``corrected_source`` in ``user-uniform`` / ``user-frame``)
  always win over scan-derived dates;
* enrichment fields (``sha256``, ``hashed_at``, ``session_ref``,
  ``last_scan_run_id``) keep the latest non-null value.

Pull merges only the active shards a machine has not applied yet into its
existing catalog; rows outside those chunks are left untouched.  Full rebuild
from shards alone produces the same aggregates.
"""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import shlex
import shutil
import socket
import sqlite3
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from . import snapshot as _snapshot
from .catalog import (
    SCHEMA_VERSION,
    connect,
    init_catalog,
)
from .snapshot import (
    FILES_COLUMNS,
    MERGE_PROTOCOL,
    SnapshotMismatchError,
    merge_file_rows,
)

SHARD_FORMAT = "domestic-soul-sniper-shard"
SHARD_FORMAT_VERSION = 1
SHARD_STORE_DIRNAME = "shard-store"
MANIFEST_NAME = "manifest.jsonl"
OBJECTS_DIRNAME = "shards"
STATE_FORMAT = "domestic-soul-sniper-shard-state"
STATE_FORMAT_VERSION = 1

REQUIRED_ENTRY_FIELDS = (
    "format",
    "format_version",
    "shard_id",
    "source",
    "chunk_path",
    "scan_run_id",
    "schema_version",
    "app_version",
    "rows",
    "bytes",
    "sha256",
    "path",
    "created_at",
    "supersedes",
)


class ShardError(Exception):
    """A shard could not be created, verified, pushed, pulled or merged."""


class ShardSchemaError(ShardError):
    """The shard store was written by a different catalog schema version."""


class ShardMismatchError(ShardError):
    """A shard payload disagrees with its manifest line (checksum or counts)."""


# --------------------------------------------------------------------------
# Paths and small helpers
# --------------------------------------------------------------------------


def shard_store_root(control_root: str | Path) -> Path:
    return Path(control_root).expanduser() / SHARD_STORE_DIRNAME


def manifest_path_local(control_root: str | Path) -> Path:
    return shard_store_root(control_root) / MANIFEST_NAME


def object_path_local(control_root: str | Path, sha256: str) -> Path:
    return shard_store_root(control_root) / OBJECTS_DIRNAME / f"{sha256}.jsonl.gz"


def shard_relpath(sha256: str) -> str:
    return f"{OBJECTS_DIRNAME}/{sha256}.jsonl.gz"


def _now_iso(now: datetime | None = None) -> str:
    moment = now or datetime.now(UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_chunk(chunk_path: str | None) -> str:
    text = str(chunk_path if chunk_path is not None else ".").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    return text or "."


def row_in_chunk(row: dict[str, Any], chunk_path: str) -> bool:
    chunk = normalize_chunk(chunk_path)
    rel = str(row.get("relative_path") or "").strip("/")
    if chunk == ".":
        return "/" not in rel
    return rel == chunk or rel.startswith(chunk + "/")


def _chunk_sql(chunk_path: str) -> tuple[str, tuple[Any, ...]]:
    """SQL clause + params narrowing ``files`` to one chunk (source excluded)."""
    chunk = normalize_chunk(chunk_path)
    if chunk == ".":
        return "instr(relative_path, '/') = 0", ()
    prefix = chunk + "/"
    return "(relative_path = ? OR substr(relative_path, 1, ?) = ?)", (
        chunk,
        len(prefix),
        prefix,
    )


def _rows_bytes(rows: Iterable[dict[str, Any]]) -> int:
    return sum(int(row.get("size_bytes") or 0) for row in rows)


def _check_entry(entry: dict[str, Any], where: str) -> None:
    if not isinstance(entry, dict):
        raise ShardError(f"shard manifest entry at {where} is not a JSON object")
    missing = [field for field in REQUIRED_ENTRY_FIELDS if field not in entry]
    if missing:
        raise ShardError(f"shard manifest entry at {where} is missing fields: {missing}")
    if entry.get("format") != SHARD_FORMAT:
        raise ShardError(
            f"unexpected shard format at {where}: {entry.get('format')!r} "
            f"(expected {SHARD_FORMAT!r})"
        )
    if entry.get("format_version") != SHARD_FORMAT_VERSION:
        raise ShardError(
            f"unsupported shard format version {entry.get('format_version')!r} at {where} "
            f"(this code supports {SHARD_FORMAT_VERSION})"
        )
    version = entry.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ShardSchemaError(
            f"shard {entry.get('source')}:{entry.get('chunk_path')} "
            f"(scan run {entry.get('scan_run_id')}) has schema version {version}, "
            f"but this code supports version {SCHEMA_VERSION}. Refusing a schema "
            "mismatch loudly; rebuild the shard with matching code (no silent migration)."
        )
    protocol = entry.get("merge_protocol")
    if protocol is not None and protocol != MERGE_PROTOCOL:
        raise ShardError(
            f"shard at {where} uses merge protocol {protocol!r}; expected {MERGE_PROTOCOL!r}"
        )


def _parse_manifest_text(text: str, where: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as exc:
            raise ShardError(f"bad shard manifest line {number} in {where}: {exc}") from exc
        _check_entry(entry, f"{where}:{number}")
        entries.append(entry)
    return entries


# --------------------------------------------------------------------------
# Building and verifying shard payloads
# --------------------------------------------------------------------------


def collect_chunk_rows(
    db_path: str | Path, source: str, chunk_path: str
) -> list[dict[str, Any]]:
    """Read the exact ``files`` rows belonging to ``(source, chunk_path)``."""
    conn = connect(db_path)
    try:
        clause, params = _chunk_sql(chunk_path)
        rows = conn.execute(
            f"SELECT {', '.join(FILES_COLUMNS)} FROM files "
            f"WHERE source = ? AND {clause} ORDER BY relative_path",
            (source, *params),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def resolve_scan_run_id(
    db_path: str | Path,
    source: str,
    chunk_path: str,
    override: str | int | None = None,
) -> str:
    """Machine-independent scan run identifier for a shard manifest line."""
    if override is not None and str(override) != "":
        return str(override)
    conn = connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT sc.scan_run_id AS run_id, sr.started_at AS started_at
            FROM scan_chunks sc
            LEFT JOIN scan_runs sr ON sr.id = sc.scan_run_id
            WHERE sc.source = ? AND sc.chunk_path = ?
            ORDER BY sc.id DESC LIMIT 1
            """,
            (source, normalize_chunk(chunk_path)),
        ).fetchone()
        run_id = row["run_id"] if row is not None else None
        started = row["started_at"] if row is not None else None
        if run_id is None:
            latest = conn.execute(
                "SELECT id, started_at FROM scan_runs WHERE source = ? "
                "ORDER BY id DESC LIMIT 1",
                (source,),
            ).fetchone()
            if latest is not None:
                run_id = latest["id"]
                started = latest["started_at"]
    finally:
        conn.close()
    host = socket.gethostname() or "unknown"
    if run_id is not None:
        return f"{host}:{run_id}" + (f"@{started}" if started else "")
    return f"{host}:manual"


def list_chunks(
    db_path: str | Path, source: str | None = None
) -> list[dict[str, Any]]:
    """Completed scanner chunks to publish, plus a files-derived fallback."""
    conn = connect(db_path)
    try:
        sql = (
            "SELECT source, chunk_path, scan_run_id FROM scan_chunks "
            "WHERE status = 'completed'"
        )
        params: list[Any] = []
        if source is not None:
            sql += " AND source = ?"
            params.append(source)
        rows = conn.execute(sql + " ORDER BY source, chunk_path", params).fetchall()
        chunks = [
            {
                "source": str(row["source"]),
                "chunk_path": normalize_chunk(row["chunk_path"]),
                "scan_run_id": row["scan_run_id"],
            }
            for row in rows
        ]
        if source is not None:
            sources = [source]
        else:
            sources = [
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT source FROM files ORDER BY source"
                ).fetchall()
            ]
        covered_sources = {chunk["source"] for chunk in chunks}
        for src in sources:
            if src in covered_sources:
                continue
            rels = [
                str(row[0])
                for row in conn.execute(
                    "SELECT relative_path FROM files WHERE source = ?", (src,)
                ).fetchall()
            ]
            tops: set[str] = set()
            for rel in rels:
                tops.add(rel.split("/", 1)[0] if "/" in rel else ".")
            for top in sorted(tops):
                chunks.append(
                    {"source": src, "chunk_path": top, "scan_run_id": None}
                )
        return sorted(chunks, key=lambda c: (c["source"], c["chunk_path"]))
    finally:
        conn.close()


def build_shard_payload(
    rows: Iterable[dict[str, Any]],
    payload_path: str | Path,
    *,
    source: str,
    chunk_path: str,
    scan_run_id: str,
    created_at: str | None = None,
    supersedes: str | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Write deterministic gzipped JSONL and return its manifest entry."""
    chunk = normalize_chunk(chunk_path)
    ordered = sorted(
        (dict(row) for row in rows),
        key=lambda row: (str(row.get("source")), str(row.get("relative_path"))),
    )
    if not ordered:
        raise ShardError(
            f"chunk {source}:{chunk} has no file rows to publish (refusing an empty shard)"
        )
    for row in ordered:
        if str(row.get("source")) != source:
            raise ShardMismatchError(
                f"row source {row.get('source')!r} does not match shard source {source!r}"
            )
        if not row_in_chunk(row, chunk):
            raise ShardMismatchError(
                f"row {row.get('relative_path')!r} does not belong to chunk {chunk!r}"
            )
    path = Path(payload_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = _snapshot._write_jsonl_gz(path, ordered)
    sha = _snapshot._sha256_file(path)
    return {
        "format": SHARD_FORMAT,
        "format_version": SHARD_FORMAT_VERSION,
        "shard_id": sha,
        "source": source,
        "chunk_path": chunk,
        "scan_run_id": str(scan_run_id),
        "schema_version": SCHEMA_VERSION,
        "app_version": app_version or __version__,
        "merge_protocol": MERGE_PROTOCOL,
        "rows": count,
        "bytes": _rows_bytes(ordered),
        "sha256": sha,
        "path": shard_relpath(sha),
        "created_at": created_at or _now_iso(),
        "supersedes": supersedes,
    }


def verify_shard_payload(
    payload_path: str | Path, entry: dict[str, Any]
) -> list[dict[str, Any]]:
    """Check one shard file against its manifest line; return its rows."""
    _check_entry(entry, f"entry for {entry.get('sha256')}")
    path = Path(payload_path)
    if not path.is_file():
        raise ShardMismatchError(f"shard payload missing: {path}")
    actual_sha = _snapshot._sha256_file(path)
    expected_sha = str(entry["sha256"])
    if actual_sha != expected_sha:
        raise ShardMismatchError(
            f"shard checksum mismatch for {entry['source']}:{entry['chunk_path']}: "
            f"manifest {expected_sha[:12]}…, payload {actual_sha[:12]}…"
        )
    if str(entry.get("shard_id")) != expected_sha:
        raise ShardMismatchError(
            f"shard id {entry.get('shard_id')!r} does not match its sha256 {expected_sha[:12]}…"
        )
    try:
        rows = _snapshot._read_jsonl_gz(path)
    except SnapshotMismatchError as exc:
        raise ShardMismatchError(str(exc)) from exc
    expected_rows = int(entry["rows"])
    if len(rows) != expected_rows:
        raise ShardMismatchError(
            f"shard row count {len(rows)} != manifest {expected_rows} for "
            f"{entry['source']}:{entry['chunk_path']}"
        )
    actual_bytes = _rows_bytes(rows)
    expected_bytes = int(entry["bytes"])
    if actual_bytes != expected_bytes:
        raise ShardMismatchError(
            f"shard byte total {actual_bytes} != manifest {expected_bytes} for "
            f"{entry['source']}:{entry['chunk_path']}"
        )
    source = str(entry["source"])
    chunk = str(entry["chunk_path"])
    for row in rows:
        if str(row.get("source")) != source:
            raise ShardMismatchError(
                f"shard {source}:{chunk} contains a row from source {row.get('source')!r}"
            )
        if not row_in_chunk(row, chunk):
            raise ShardMismatchError(
                f"shard {source}:{chunk} contains row {row.get('relative_path')!r} "
                "outside its chunk"
            )
    return rows


# --------------------------------------------------------------------------
# Manifest (append-only) and active shard resolution
# --------------------------------------------------------------------------


def read_manifest_local(
    control_root: str | Path, *, allow_missing: bool = False
) -> list[dict[str, Any]]:
    path = manifest_path_local(control_root)
    if not path.is_file():
        if allow_missing:
            return []
        raise ShardError(
            f"no shard manifest at {path} (push a shard first with `photo catalog shards push`)"
        )
    return _parse_manifest_text(path.read_text(encoding="utf-8"), str(path))


def active_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve the append-only manifest to one active shard per chunk."""
    superseded: set[str] = set()
    for entry in entries:
        if entry.get("supersedes"):
            superseded.add(str(entry["supersedes"]))
    active: dict[tuple[str, str], dict[str, Any]] = {}
    last_by_key: dict[tuple[str, str], str] = {}
    for entry in entries:
        key = (str(entry["source"]), str(entry["chunk_path"]))
        sup = entry.get("supersedes")
        if sup:
            prior = last_by_key.get(key)
            if prior != str(sup):
                raise ShardError(
                    f"shard {entry['shard_id'][:12]}… for {key} supersedes {str(sup)[:12]}… "
                    f"but the previous shard for that chunk is {prior or 'none'}"
                )
        last_by_key[key] = str(entry["shard_id"])
    for entry in entries:
        if str(entry["shard_id"]) in superseded:
            continue
        key = (str(entry["source"]), str(entry["chunk_path"]))
        if key in active:
            raise ShardError(
                f"manifest has two active shards for {key[0]}:{key[1]} "
                f"({active[key]['shard_id'][:12]}… and {entry['shard_id'][:12]}…); "
                "missing supersedes link"
            )
        active[key] = entry
    active_ids = {str(entry["shard_id"]) for entry in active.values()}
    return [entry for entry in entries if str(entry["shard_id"]) in active_ids]


def _canonical_totals(
    active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]]
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    all_rows = [row for _, rows in active_rows for row in rows]
    merged = merge_file_rows(all_rows)
    entry_rows = sum(len(rows) for _, rows in active_rows)
    totals = {
        "chunks": len(active_rows),
        "shards": len(active_rows),
        "rows": len(merged),
        "bytes": _rows_bytes(merged),
        "entry_rows": entry_rows,
        "overlap_rows": max(0, entry_rows - len(merged)),
    }
    return totals, merged


def append_manifest_local(
    control_root: str | Path, entry: dict[str, Any]
) -> dict[str, Any]:
    """Append one line under a lock; identical sha256 is a quiet no-op."""
    _check_entry(entry, "incoming entry")
    store = shard_store_root(control_root)
    store.mkdir(parents=True, exist_ok=True)
    (store / OBJECTS_DIRNAME).mkdir(parents=True, exist_ok=True)
    manifest = store / MANIFEST_NAME
    lock_path = store / ".manifest.lock"
    with open(lock_path, "w", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        entries = read_manifest_local(control_root, allow_missing=True)
        key = (str(entry["source"]), str(entry["chunk_path"]), str(entry["scan_run_id"]))
        sha = str(entry["sha256"])
        for existing in entries:
            if str(existing["sha256"]) == sha:
                if (
                    str(existing["source"]),
                    str(existing["chunk_path"]),
                    int(existing["rows"]),
                    int(existing["bytes"]),
                ) != (
                    key[0],
                    key[1],
                    int(entry["rows"]),
                    int(entry["bytes"]),
                ):
                    raise ShardMismatchError(
                        f"sha256 {sha[:12]}… is already recorded for "
                        f"{existing['source']}:{existing['chunk_path']} with different "
                        "source, chunk or counts; refusing conflicting push"
                    )
                return {"entry": existing, "created": False}
            if (
                str(existing["source"]),
                str(existing["chunk_path"]),
                str(existing["scan_run_id"]),
            ) == key:
                raise ShardMismatchError(
                    f"shard for {key[0]}:{key[1]} scan run {key[2]} is already recorded "
                    f"with checksum {existing['sha256'][:12]}…; refusing conflicting "
                    f"payload {sha[:12]}…"
                )
        final = dict(entry)
        active = active_entries(entries)
        prev = next(
            (
                item
                for item in active
                if (str(item["source"]), str(item["chunk_path"]))
                == (key[0], key[1])
            ),
            None,
        )
        prev_id = str(prev["shard_id"]) if prev is not None else None
        provided = final.get("supersedes")
        if provided is None:
            final["supersedes"] = prev_id
        elif str(provided) != prev_id:
            raise ShardMismatchError(
                f"shard supersedes {str(provided)[:12]}… but the active shard for "
                f"{key[0]}:{key[1]} is {prev_id or 'none'}"
            )
        line = (
            json.dumps(final, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        )
        with open(manifest, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        readback = read_manifest_local(control_root)
        if not any(item == final for item in readback):
            raise ShardMismatchError(
                f"manifest readback at {manifest} does not contain the appended line"
            )
        return {"entry": final, "created": True}


def _store_payload_local(
    payload_path: Path, control_root: str | Path, entry: dict[str, Any]
) -> Path:
    dest = object_path_local(control_root, str(entry["sha256"]))
    dest.parent.mkdir(parents=True, exist_ok=True)
    actual = _snapshot._sha256_file(dest) if dest.is_file() else None
    if actual != str(entry["sha256"]):
        tmp = dest.with_name(dest.name + f".{os.getpid()}.tmp")
        shutil.copyfile(payload_path, tmp)
        os.replace(tmp, dest)
        actual = _snapshot._sha256_file(dest)
    if actual != str(entry["sha256"]):
        raise ShardMismatchError(
            f"stored shard checksum mismatch at {dest}: {str(actual)[:12]}…"
        )
    return dest


def push_prepared_shard_local(
    payload_path: str | Path, entry: dict[str, Any], control_root: str | Path
) -> dict[str, Any]:
    """Verify a prepared payload against its manifest line, then store it."""
    _check_entry(entry, "incoming entry")
    rows = verify_shard_payload(payload_path, entry)
    entries = read_manifest_local(control_root, allow_missing=True)
    existing = next(
        (item for item in entries if str(item["shard_id"]) == str(entry["shard_id"])),
        None,
    )
    if existing is not None:
        verify_shard_payload(payload_path, existing)
        _store_payload_local(Path(payload_path), control_root, existing)
        return {
            "status": "noop",
            "shard": existing,
            "rows": len(rows),
            "store": str(shard_store_root(control_root)),
            "verified": True,
        }
    _store_payload_local(Path(payload_path), control_root, entry)
    appended = append_manifest_local(control_root, entry)
    status = "pushed" if appended["created"] else "noop"
    return {
        "status": status,
        "shard": appended["entry"],
        "rows": len(rows),
        "store": str(shard_store_root(control_root)),
        "verified": True,
    }


def _seed_cache(
    db_path: str | Path, payload_path: str | Path, entry: dict[str, Any]
) -> None:
    """Keep a local copy of a shard this machine just pushed."""
    dest = _cached_path(default_cache_dir(db_path), entry)
    sha = str(entry["sha256"])
    if dest.is_file() and _snapshot._sha256_file(dest) == sha:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{os.getpid()}.tmp")
    shutil.copyfile(payload_path, tmp)
    os.replace(tmp, dest)


def push_shard_from_db_local(
    db_path: str | Path,
    control_root: str | Path,
    *,
    source: str,
    chunk_path: str,
    scan_run_id: str | int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export one chunk from the local catalog and push its shard."""
    chunk = normalize_chunk(chunk_path)
    rows = collect_chunk_rows(db_path, source, chunk)
    run_id = resolve_scan_run_id(db_path, source, chunk, scan_run_id)
    with tempfile.TemporaryDirectory(prefix="dss-shard-") as tmpdir:
        payload = Path(tmpdir) / "shard.jsonl.gz"
        entry = build_shard_payload(
            rows,
            payload,
            source=source,
            chunk_path=chunk,
            scan_run_id=run_id,
            created_at=_now_iso(now),
        )
        result = push_prepared_shard_local(payload, entry, control_root)
        _seed_cache(db_path, payload, result["shard"])
        return result


# --------------------------------------------------------------------------
# Local state (which shards this machine already applied) and cache
# --------------------------------------------------------------------------


def default_cache_dir(db_path: str | Path) -> Path:
    return Path(str(Path(db_path).expanduser()) + ".shard-cache")


def _state_path(db_path: str | Path) -> Path:
    return Path(str(Path(db_path).expanduser()) + ".shards.json")


def _read_state(db_path: str | Path) -> dict[str, Any]:
    path = _state_path(db_path)
    if not path.is_file():
        return {
            "format": STATE_FORMAT,
            "format_version": STATE_FORMAT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "applied": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ShardError(f"bad shard state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ShardError(f"bad shard state file {path}: not an object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ShardSchemaError(
            f"shard state {path} is schema version {data.get('schema_version')}, "
            f"but this code supports version {SCHEMA_VERSION}; refusing loudly"
        )
    applied = data.get("applied")
    if not isinstance(applied, dict):
        applied = {}
    return {
        "format": STATE_FORMAT,
        "format_version": STATE_FORMAT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "applied": {str(k): v for k, v in applied.items()},
    }


def _write_state(db_path: str | Path, applied: dict[str, Any]) -> None:
    path = _state_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": STATE_FORMAT,
        "format_version": STATE_FORMAT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "applied": applied,
    }
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _entry_summary(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": entry["source"],
        "chunk_path": entry["chunk_path"],
        "scan_run_id": entry["scan_run_id"],
        "rows": entry["rows"],
        "bytes": entry["bytes"],
        "sha256": entry["sha256"],
        "created_at": entry["created_at"],
    }


def _cached_path(cache_dir: str | Path, entry: dict[str, Any]) -> Path:
    return Path(cache_dir).expanduser() / f"{entry['sha256']}.jsonl.gz"


def _ensure_cached_local(
    control_root: str | Path,
    entry: dict[str, Any],
    cache_dir: str | Path,
) -> bool:
    dest = _cached_path(cache_dir, entry)
    sha = str(entry["sha256"])
    if dest.is_file() and _snapshot._sha256_file(dest) == sha:
        return False
    src = object_path_local(control_root, sha)
    if not src.is_file():
        raise ShardMismatchError(
            f"manifest lists shard {sha[:12]}… but its blob is missing: {src}"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{os.getpid()}.tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
    return True


# --------------------------------------------------------------------------
# Merge into an existing catalog / rebuild from shards
# --------------------------------------------------------------------------


def _ensure_shard_run(conn: sqlite3.Connection, entry: dict[str, Any]) -> int:
    marker = (
        f"shard:{entry['source']}:{entry['chunk_path']}:{entry['scan_run_id']}"
    )
    row = conn.execute(
        "SELECT id FROM scan_runs WHERE source = ? AND root_path = ?",
        (entry["source"], marker),
    ).fetchone()
    if row is not None:
        return int(row[0])
    cur = conn.execute(
        """
        INSERT INTO scan_runs (
            source, root_path, started_at, finished_at, status, files_seen, total_bytes
        ) VALUES (?, ?, ?, ?, 'completed', ?, ?)
        """,
        (
            entry["source"],
            marker,
            entry["created_at"],
            entry["created_at"],
            int(entry["rows"]),
            int(entry["bytes"]),
        ),
    )
    return int(cur.lastrowid or 0)


def _table_file_totals(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS rows, COALESCE(SUM(size_bytes), 0) AS bytes FROM files"
    ).fetchone()
    return {"rows": int(row["rows"]), "bytes": int(row["bytes"])}


def db_file_totals(db_path: str | Path) -> dict[str, int]:
    path = Path(db_path).expanduser()
    if not path.is_file() or path.stat().st_size == 0:
        return {"rows": 0, "bytes": 0}
    conn = connect(path)
    try:
        return _table_file_totals(conn)
    finally:
        conn.close()


def _merge_into_db(
    db_path: str | Path,
    active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    *,
    rebuild: bool,
) -> dict[str, Any]:
    """Upsert shard rows into a catalog using the shard-merge-v1 rules."""
    db_file = Path(db_path).expanduser()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    previous_version = SCHEMA_VERSION
    temp_db: Path | None = None
    if rebuild:
        temp_db = db_file.with_name(f".{db_file.name}.rebuild-{os.getpid()}.tmp")
        for leftover in (
            temp_db,
            Path(f"{temp_db}-wal"),
            Path(f"{temp_db}-shm"),
        ):
            if leftover.exists():
                leftover.unlink()
        target = temp_db
    else:
        target = db_file
    try:
        info = init_catalog(target)
        previous_version = int(info.get("previous_version") or 0)
        conn = connect(target)
        try:
            incoming_rows: list[dict[str, Any]] = []
            for entry, rows in active_rows:
                run_id = _ensure_shard_run(conn, entry)
                for row in rows:
                    copy = dict(row)
                    copy["last_scan_run_id"] = run_id
                    incoming_rows.append(copy)
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for entry, _ in active_rows:
                clause, params = _chunk_sql(entry["chunk_path"])
                fetched = conn.execute(
                    f"SELECT {', '.join(FILES_COLUMNS)} FROM files "
                    f"WHERE source = ? AND {clause}",
                    (entry["source"], *params),
                ).fetchall()
                for row in fetched:
                    record = dict(row)
                    existing_map[(str(record["source"]), str(record["relative_path"]))] = (
                        record
                    )
            incoming_map = {
                (str(row["source"]), str(row["relative_path"])): row
                for row in incoming_rows
            }
            merged = merge_file_rows(
                [*incoming_map.values(), *existing_map.values()]
            )
            to_write = [
                row
                for row in merged
                if (str(row["source"]), str(row["relative_path"])) in incoming_map
            ]
            placeholders = ", ".join("?" for _ in FILES_COLUMNS)
            update_cols = [
                col for col in FILES_COLUMNS if col not in ("source", "relative_path")
            ]
            update_sql = ", ".join(
                f"{col} = excluded.{col}" for col in update_cols
            )
            conn.executemany(
                f"INSERT INTO files ({', '.join(FILES_COLUMNS)}) VALUES ({placeholders}) "
                f"ON CONFLICT (source, relative_path) DO UPDATE SET {update_sql}",
                [[row.get(col) for col in FILES_COLUMNS] for row in to_write],
            )
            # Every shard row must now exist in the catalog.
            present: set[tuple[str, str]] = set()
            for entry, _ in active_rows:
                clause, params = _chunk_sql(entry["chunk_path"])
                for row in conn.execute(
                    f"SELECT source, relative_path FROM files "
                    f"WHERE source = ? AND {clause}",
                    (entry["source"], *params),
                ).fetchall():
                    present.add((str(row[0]), str(row[1])))
            missing = [key for key in incoming_map if key not in present]
            if missing:
                raise ShardMismatchError(
                    f"merged catalog is missing {len(missing)} shard rows "
                    f"(first: {missing[0][0]}:{missing[0][1]})"
                )
            if rebuild:
                totals = _table_file_totals(conn)
                expected_totals, _ = _canonical_totals(active_rows)
                if totals["rows"] != expected_totals["rows"] or totals["bytes"] != (
                    expected_totals["bytes"]
                ):
                    raise ShardMismatchError(
                        f"rebuilt catalog totals {totals} != shard totals "
                        f"{ {'rows': expected_totals['rows'], 'bytes': expected_totals['bytes']} }"
                    )
            conn.commit()
            if rebuild:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA journal_mode = DELETE")
        finally:
            conn.close()
        if rebuild and temp_db is not None:
            for suffix in ("-wal", "-shm"):
                stray = Path(f"{temp_db}{suffix}")
                if stray.exists():
                    stray.unlink()
            os.replace(temp_db, db_file)
            temp_db = None
    except Exception:
        if temp_db is not None:
            for leftover in (
                temp_db,
                Path(f"{temp_db}-wal"),
                Path(f"{temp_db}-shm"),
            ):
                if leftover.exists():
                    leftover.unlink()
        raise
    return {"previous_version": previous_version, "rebuilt": rebuild}


def _apply_pull(
    db_path: str | Path,
    active: list[dict[str, Any]],
    active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    *,
    fetched: list[str],
    skipped: list[str],
    rebuild: bool,
    force: bool,
    store: str,
) -> dict[str, Any]:
    totals, _merged_rows = _canonical_totals(active_rows)
    db_file = Path(db_path).expanduser()
    exists_nonempty = db_file.is_file() and db_file.stat().st_size > 0
    if rebuild and exists_nonempty and not force:
        raise ShardError(
            f"refusing to rebuild over existing catalog {db_file} "
            "(pass --force to replace it)"
        )
    state = _read_state(db_file)
    applied_prev = dict(state["applied"])
    do_rebuild = rebuild or not exists_nonempty
    to_apply: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    if do_rebuild:
        to_apply = list(active_rows)
    else:
        to_apply = [
            (entry, rows)
            for entry, rows in active_rows
            if str(entry["shard_id"]) not in applied_prev
        ]
    previous_version = SCHEMA_VERSION
    if to_apply:
        outcome = _merge_into_db(db_file, to_apply, rebuild=do_rebuild)
        previous_version = int(outcome["previous_version"])
    applied = {
        shard_id: meta
        for shard_id, meta in applied_prev.items()
        if shard_id in {str(entry["shard_id"]) for entry in active}
    }
    if to_apply:
        for entry, _ in to_apply:
            applied[str(entry["shard_id"])] = _entry_summary(entry)
        _write_state(db_file, applied)
    db_totals = db_file_totals(db_file)
    if do_rebuild:
        expected = {"rows": totals["rows"], "bytes": totals["bytes"]}
        if db_totals != expected:
            raise ShardMismatchError(
                f"rebuilt catalog totals {db_totals} != manifest totals {expected}"
            )
    return {
        "mode": "rebuild" if do_rebuild else "merge",
        "db": str(db_file),
        "store": store,
        "schema_version": SCHEMA_VERSION,
        "previous_schema_version": previous_version,
        "counts": {
            "rows": totals["rows"],
            "chunks": totals["chunks"],
            "bytes": totals["bytes"],
        },
        "manifest": totals,
        "db_totals": db_totals,
        "rows_applied": sum(len(rows) for _, rows in to_apply),
        "applied_shards": [str(entry["shard_id"]) for entry, _ in to_apply],
        "fetched": fetched,
        "skipped": skipped,
        "verified": True,
    }


def _load_active_rows_local(
    control_root: str | Path,
    active: list[dict[str, Any]],
    cache_dir: str | Path,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], list[str], list[str]]:
    fetched: list[str] = []
    skipped: list[str] = []
    active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for entry in active:
        was_fetched = _ensure_cached_local(control_root, entry, cache_dir)
        if was_fetched:
            fetched.append(str(entry["shard_id"]))
        else:
            skipped.append(str(entry["shard_id"]))
        rows = verify_shard_payload(_cached_path(cache_dir, entry), entry)
        active_rows.append((entry, rows))
    return active_rows, fetched, skipped


def pull_shards_local(
    control_root: str | Path,
    db_path: str | Path,
    *,
    cache_dir: str | Path | None = None,
    rebuild: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Merge missing shards from a local control folder into a catalog."""
    entries = read_manifest_local(control_root)
    active = active_entries(entries)
    if not active:
        raise ShardError(f"shard manifest at {shard_store_root(control_root)} has no active shards")
    cache = Path(cache_dir).expanduser() if cache_dir else default_cache_dir(db_path)
    active_rows, fetched, skipped = _load_active_rows_local(control_root, active, cache)
    return _apply_pull(
        db_path,
        active,
        active_rows,
        fetched=fetched,
        skipped=skipped,
        rebuild=rebuild,
        force=force,
        store=str(shard_store_root(control_root)),
    )


def rebuild_from_store_local(
    control_root: str | Path,
    db_path: str | Path,
    *,
    force: bool = False,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Delete-and-rebuild path: rebuild the catalog purely from shards."""
    return pull_shards_local(
        control_root,
        db_path,
        cache_dir=cache_dir,
        rebuild=True,
        force=force,
    )


# --------------------------------------------------------------------------
# Remote transport (SSH + rsync), mirroring snapshot.py
# --------------------------------------------------------------------------


def _remote_paths(remote_control_root: str) -> tuple[str, str, str]:
    root = remote_control_root.rstrip("/") or "/"
    store = posixpath.join(root, SHARD_STORE_DIRNAME)
    manifest = posixpath.join(store, MANIFEST_NAME)
    objects = posixpath.join(store, OBJECTS_DIRNAME)
    return store, manifest, objects


def read_manifest_remote(
    host: str, remote_control_root: str, *, allow_missing: bool = False
) -> list[dict[str, Any]]:
    _store, manifest, _ = _remote_paths(remote_control_root)
    probe = _snapshot._ssh_run(
        host, f"test -f {shlex.quote(manifest)}", check=False
    )
    if probe.returncode != 0:
        if allow_missing:
            return []
        raise ShardError(
            f"no shard manifest at {host}:{manifest} "
            "(push a shard first with `photo catalog shards push`)"
        )
    proc = _snapshot._ssh_run(host, f"cat {shlex.quote(manifest)}")
    return _parse_manifest_text(proc.stdout, f"{host}:{manifest}")


def _append_manifest_remote(
    host: str, remote_control_root: str, entry: dict[str, Any]
) -> bool:
    """Append one line on the NAS under an mkdir lock.  False = already present."""
    _check_entry(entry, "incoming entry")
    store, manifest, objects = _remote_paths(remote_control_root)
    lock = posixpath.join(store, ".manifest.lock")
    shard_needle = shlex.quote('"shard_id":"' + str(entry["shard_id"]) + '"')
    manifest_q = shlex.quote(manifest)
    script = (
        f"mkdir -p {shlex.quote(objects)} && "
        f"lock={shlex.quote(lock)}; i=0; "
        "while ! mkdir \"$lock\" 2>/dev/null; do "
        "i=$((i+1)); "
        "if [ \"$i\" -gt 150 ]; then echo 'manifest lock busy' >&2; exit 1; fi; "
        "sleep 0.2; "
        "done; "
        "trap 'rmdir \"$lock\"' EXIT; "
        f"if [ -f {manifest_q} ] && grep -Fq {shard_needle} {manifest_q}; "
        "then exit 3; fi; "
        f"cat >> {manifest_q}"
    )
    line = (
        json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    )
    proc = _snapshot._ssh_run(host, script, check=False, input_text=line)
    if proc.returncode == 3:
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise ShardError(f"ssh {host} append manifest failed: {reason}")
    return True


def _ensure_cached_remote(
    host: str,
    remote_control_root: str,
    entry: dict[str, Any],
    cache_dir: str | Path,
) -> bool:
    dest = _cached_path(cache_dir, entry)
    sha = str(entry["sha256"])
    if dest.is_file() and _snapshot._sha256_file(dest) == sha:
        return False
    _, _, objects = _remote_paths(remote_control_root)
    remote_blob = posixpath.join(objects, f"{sha}.jsonl.gz")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{os.getpid()}.tmp")
    _snapshot._rsync(f"{host}:{remote_blob}", str(tmp))
    if _snapshot._sha256_file(tmp) != sha:
        tmp.unlink(missing_ok=True)
        raise ShardMismatchError(
            f"pulled shard {sha[:12]}… from {host}:{remote_blob} has a bad checksum"
        )
    os.replace(tmp, dest)
    return True


def push_prepared_shard_remote(
    payload_path: str | Path,
    entry: dict[str, Any],
    host: str,
    remote_control_root: str,
) -> dict[str, Any]:
    """Verify a prepared payload, upload it, then append its manifest line."""
    _check_entry(entry, "incoming entry")
    rows = verify_shard_payload(payload_path, entry)
    entries = read_manifest_remote(host, remote_control_root, allow_missing=True)
    existing = next(
        (item for item in entries if str(item["shard_id"]) == str(entry["shard_id"])),
        None,
    )
    if existing is not None:
        verify_shard_payload(payload_path, existing)
        return {
            "status": "noop",
            "shard": existing,
            "rows": len(rows),
            "store": f"{host}:{_remote_paths(remote_control_root)[0]}",
            "remote": True,
            "verified": True,
        }
    key = (str(entry["source"]), str(entry["chunk_path"]), str(entry["scan_run_id"]))
    for item in entries:
        if (
            str(item["source"]),
            str(item["chunk_path"]),
            str(item["scan_run_id"]),
        ) == key:
            raise ShardMismatchError(
                f"shard for {key[0]}:{key[1]} scan run {key[2]} is already recorded on "
                f"{host} with checksum {item['sha256'][:12]}…; refusing conflicting "
                f"payload {str(entry['sha256'])[:12]}…"
            )
    final = dict(entry)
    active = active_entries(entries)
    prev = next(
        (
            item
            for item in active
            if (str(item["source"]), str(item["chunk_path"])) == (key[0], key[1])
        ),
        None,
    )
    prev_id = str(prev["shard_id"]) if prev is not None else None
    provided = final.get("supersedes")
    if provided is None:
        final["supersedes"] = prev_id
    elif str(provided) != prev_id:
        raise ShardMismatchError(
            f"shard supersedes {str(provided)[:12]}… but the active shard for "
            f"{key[0]}:{key[1]} on {host} is {prev_id or 'none'}"
        )
    store, _, objects = _remote_paths(remote_control_root)
    _snapshot._ssh_run(host, f"mkdir -p {shlex.quote(objects)}")
    remote_blob = posixpath.join(objects, f"{final['sha256']}.jsonl.gz")
    _snapshot._rsync(str(payload_path), f"{host}:{remote_blob}")
    created = _append_manifest_remote(host, remote_control_root, final)
    readback = read_manifest_remote(host, remote_control_root, allow_missing=True)
    match = next(
        (item for item in readback if str(item["shard_id"]) == str(final["shard_id"])),
        None,
    )
    if match is None or int(match["rows"]) != int(final["rows"]):
        raise ShardMismatchError(
            f"manifest readback from {host}:{store} does not match the pushed shard"
        )
    return {
        "status": "pushed" if created else "noop",
        "shard": match,
        "rows": len(rows),
        "store": f"{host}:{store}",
        "remote": True,
        "verified": True,
    }


def push_shard_from_db_remote(
    db_path: str | Path,
    host: str,
    remote_control_root: str,
    *,
    source: str,
    chunk_path: str,
    scan_run_id: str | int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    chunk = normalize_chunk(chunk_path)
    rows = collect_chunk_rows(db_path, source, chunk)
    run_id = resolve_scan_run_id(db_path, source, chunk, scan_run_id)
    with tempfile.TemporaryDirectory(prefix="dss-shard-") as tmpdir:
        payload = Path(tmpdir) / "shard.jsonl.gz"
        entry = build_shard_payload(
            rows,
            payload,
            source=source,
            chunk_path=chunk,
            scan_run_id=run_id,
            created_at=_now_iso(now),
        )
        result = push_prepared_shard_remote(payload, entry, host, remote_control_root)
        _seed_cache(db_path, payload, result["shard"])
        return result


def pull_shards_remote(
    host: str,
    remote_control_root: str,
    db_path: str | Path,
    *,
    cache_dir: str | Path | None = None,
    rebuild: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch shards this machine lacks from the NAS, then merge them."""
    entries = read_manifest_remote(host, remote_control_root)
    active = active_entries(entries)
    if not active:
        raise ShardError(
            f"shard manifest at {host}:{_remote_paths(remote_control_root)[1]} "
            "has no active shards"
        )
    cache = Path(cache_dir).expanduser() if cache_dir else default_cache_dir(db_path)
    fetched: list[str] = []
    skipped: list[str] = []
    active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for entry in active:
        was_fetched = _ensure_cached_remote(host, remote_control_root, entry, cache)
        if was_fetched:
            fetched.append(str(entry["shard_id"]))
        else:
            skipped.append(str(entry["shard_id"]))
        rows = verify_shard_payload(_cached_path(cache, entry), entry)
        active_rows.append((entry, rows))
    return _apply_pull(
        db_path,
        active,
        active_rows,
        fetched=fetched,
        skipped=skipped,
        rebuild=rebuild,
        force=force,
        store=f"{host}:{_remote_paths(remote_control_root)[0]}",
    )


# --------------------------------------------------------------------------
# Push-all helpers, status, human formatting
# --------------------------------------------------------------------------


def _push_targets(
    db_path: str | Path, source: str | None, chunks: list[str] | None
) -> tuple[list[tuple[str, str]], bool]:
    if chunks:
        if not source:
            raise ShardError("--chunk needs --source")
        return [(source, normalize_chunk(chunk)) for chunk in chunks], True
    targets = [
        (str(chunk["source"]), str(chunk["chunk_path"]))
        for chunk in list_chunks(db_path, source)
    ]
    return targets, False


def push_chunks_local(
    db_path: str | Path,
    control_root: str | Path,
    *,
    source: str | None = None,
    chunks: list[str] | None = None,
    scan_run_id: str | int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    targets, explicit = _push_targets(db_path, source, chunks)
    results: list[dict[str, Any]] = []
    pushed = noop = skipped_empty = 0
    for src, chunk in targets:
        if not explicit and not collect_chunk_rows(db_path, src, chunk):
            results.append(
                {
                    "status": "skipped",
                    "source": src,
                    "chunk_path": chunk,
                    "rows": 0,
                    "reason": "empty chunk",
                }
            )
            skipped_empty += 1
            continue
        result = push_shard_from_db_local(
            db_path,
            control_root,
            source=src,
            chunk_path=chunk,
            scan_run_id=scan_run_id,
            now=now,
        )
        results.append(result)
        if result["status"] == "pushed":
            pushed += 1
        else:
            noop += 1
    return {
        "store": str(shard_store_root(control_root)),
        "root": str(Path(control_root).expanduser()),
        "results": results,
        "pushed": pushed,
        "noop": noop,
        "skipped": skipped_empty,
        "verified": True,
    }


def push_chunks_remote(
    db_path: str | Path,
    host: str,
    remote_control_root: str,
    *,
    source: str | None = None,
    chunks: list[str] | None = None,
    scan_run_id: str | int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    targets, explicit = _push_targets(db_path, source, chunks)
    results: list[dict[str, Any]] = []
    pushed = noop = skipped_empty = 0
    for src, chunk in targets:
        if not explicit and not collect_chunk_rows(db_path, src, chunk):
            results.append(
                {
                    "status": "skipped",
                    "source": src,
                    "chunk_path": chunk,
                    "rows": 0,
                    "reason": "empty chunk",
                }
            )
            skipped_empty += 1
            continue
        result = push_shard_from_db_remote(
            db_path,
            host,
            remote_control_root,
            source=src,
            chunk_path=chunk,
            scan_run_id=scan_run_id,
            now=now,
        )
        results.append(result)
        if result["status"] == "pushed":
            pushed += 1
        else:
            noop += 1
    store, _, _ = _remote_paths(remote_control_root)
    return {
        "store": f"{host}:{store}",
        "root": f"{host}:{remote_control_root.rstrip('/')}",
        "results": results,
        "pushed": pushed,
        "noop": noop,
        "skipped": skipped_empty,
        "remote": True,
        "verified": True,
    }


def shard_status_local(control_root: str | Path, *, verify: bool = False) -> dict[str, Any]:
    entries = read_manifest_local(control_root, allow_missing=True)
    active = active_entries(entries)
    totals: dict[str, int]
    if verify:
        active_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for entry in active:
            rows = verify_shard_payload(
                object_path_local(control_root, str(entry["sha256"])), entry
            )
            active_rows.append((entry, rows))
        totals, _ = _canonical_totals(active_rows)
    else:
        totals = {
            "chunks": len(active),
            "shards": len(active),
            "rows": sum(int(entry["rows"]) for entry in active),
            "bytes": sum(int(entry["bytes"]) for entry in active),
            "entry_rows": sum(int(entry["rows"]) for entry in active),
            "overlap_rows": 0,
        }
    return {
        "store": str(shard_store_root(control_root)),
        "manifest": str(manifest_path_local(control_root)),
        "entries": len(entries),
        "active": len(active),
        "chunks": totals["chunks"],
        "shards": totals["shards"],
        "rows": totals["rows"],
        "bytes": totals["bytes"],
        "entry_rows": totals["entry_rows"],
        "overlap_rows": totals["overlap_rows"],
        "schema_version": SCHEMA_VERSION,
        "verified": bool(verify),
    }


def shard_status_remote(
    host: str, remote_control_root: str, *, verify: bool = False
) -> dict[str, Any]:
    if verify:
        raise ShardError(
            "shards status --verify needs a local --root; remote verification would "
            "have to fetch every shard payload"
        )
    entries = read_manifest_remote(host, remote_control_root, allow_missing=True)
    active = active_entries(entries)
    store, manifest, _ = _remote_paths(remote_control_root)
    chunk_keys = {(str(e["source"]), str(e["chunk_path"])) for e in active}
    return {
        "store": f"{host}:{store}",
        "manifest": f"{host}:{manifest}",
        "entries": len(entries),
        "active": len(active),
        "chunks": len(chunk_keys),
        "shards": len(active),
        "rows": sum(int(entry["rows"]) for entry in active),
        "bytes": sum(int(entry["bytes"]) for entry in active),
        "schema_version": SCHEMA_VERSION,
        "remote": True,
        "verified": False,
    }


def format_shards_human(result: dict[str, Any]) -> str:
    lines: list[str] = []
    mode = result.get("mode")
    if mode:
        lines.append(f"shards {mode}: {result.get('store', '')}")
    else:
        lines.append(f"shards: {result.get('store', '')}")
    if result.get("pushed") is not None:
        lines.append(
            f"pushed: {result.get('pushed', 0)} new, {result.get('noop', 0)} unchanged, "
            f"{result.get('skipped', 0)} empty"
        )
        for item in result.get("results", []):
            if item.get("status") == "skipped":
                lines.append(
                    f"  skip {item.get('source')}:{item.get('chunk_path')} "
                    f"({item.get('reason', 'empty')})"
                )
            else:
                shard = item.get("shard") or {}
                lines.append(
                    f"  {item.get('status')}: {shard.get('source')}:{shard.get('chunk_path')} "
                    f"scan_run={shard.get('scan_run_id')} rows={shard.get('rows')} "
                    f"sha256={str(shard.get('sha256'))[:12]}…"
                )
    if result.get("entries") is not None and "chunks" in result:
        lines.append(
            f"manifest: {result.get('entries', 0)} lines, {result.get('active', 0)} active"
        )
    if "counts" in result:
        counts = result["counts"]
        lines.append(
            f"counts:   chunks={counts.get('chunks', 0)} rows={counts.get('rows', 0)} "
            f"bytes={counts.get('bytes', 0)}"
        )
    elif "rows" in result:
        lines.append(
            f"rows:     {result.get('rows', 0)} bytes={result.get('bytes', 0)}"
        )
    if "rows_applied" in result:
        lines.append(
            f"applied:  {len(result.get('applied_shards', []))} shards, "
            f"{result.get('rows_applied', 0)} rows "
            f"(fetched={len(result.get('fetched', []))}, "
            f"cached={len(result.get('skipped', []))})"
        )
    if result.get("db_totals"):
        db_totals = result["db_totals"]
        lines.append(
            f"db:       rows={db_totals.get('rows', 0)} bytes={db_totals.get('bytes', 0)}"
        )
    if result.get("verified"):
        lines.append("verified: checksums, row counts, byte totals and manifest totals match")
    return "\n".join(lines)
