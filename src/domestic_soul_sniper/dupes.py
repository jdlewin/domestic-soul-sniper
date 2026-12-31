"""Exact-duplicate detection over the catalog (GSD-295).

Three steps, none of which moves, renames, tags or deletes a file:

``candidates``
    Group catalog rows by identical ``size_bytes``.  A file whose size is
    unique cannot be a byte-for-byte copy of anything, so it is skipped.  Rows
    inside a group are sorted so likely twins sit together: the filename with
    add-on suffixes (``-1``, ``-2``, ``-theta``, ...) stripped is the sort key.
    Reads the catalog only: no file reads, no network.

``hash``
    Stream-hash only the candidate files (local stand-in folder or over SSH
    through the shipped ``nas_sync.py`` ``--hash`` mode from GSD-303, so there
    is no new remote script).  Stores ``sha256`` and ``hashed_at`` back into
    ``files``.  One NAS folder at a time, resumable per file: rows that already
    carry a sha256 are skipped, and the stored size is checked against the
    live file first (a mismatch is skipped, not hashed).  Originals are opened
    read-only.

``report``
    Exact-duplicate groups (same sha256), copies per group, reclaimable bytes
    = size x (copies - 1), rolled up per folder-month, plus a canonical keeper
    per group chosen by :func:`keeper_sort_key`.  Nothing is deleted here; the
    keeper rule is written down for human approval in the README.

Near-duplicates (re-exports with different bytes) are deliberately out of
scope: two rows only group when their sha256 matches.
"""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import (
    LIVE_FILES,
    _inspect,
    _month_label,
    connect,
    default_catalog_path,
    utc_now_iso,
)
from .config import UserConfig, load_config
from .paths import DEFAULT_DUPES_REMOTE_ROOT
from .remote_scan import resolve_host, resolve_python
from .snapshot import SnapshotError, _rsync, _ssh_run
from .sync import (
    HASH_SSH_TIMEOUT,
    SyncError,
    Target,
    hash_target,
    list_target,
)

#: Files per remote ``--hash`` round trip.  Small enough that the remote
#: command line stays short, big enough that a folder is not chatty.
HASH_BATCH_SIZE = 25
HASH_ORDER_MODES = ("potential", "path")

#: Label used when a folder has no year-month token to name its month.
UNKNOWN_MONTH = "(unknown)"

#: The keeper rule, in one sentence.  First rule that decides wins.
KEEPER_RULE = (
    "canonical keeper, first rule that decides wins: "
    "(1) a path a session already references (session_ref is set); "
    "(2) earliest year folder; "
    "(3) shortest path; "
    "(4) alphabetical path"
)

#: Add-on endings that mean "another copy of the same frame".
_TWIN_SUFFIX = re.compile(
    r"(?:[-_ ](?:\d+|theta\d*|copy\d*|edit(?:ed)?\d*|edited))$",
    re.IGNORECASE,
)

ZERO_GB = 1_000_000_000


class DupesError(Exception):
    """The duplicate pass could not be planned or run."""


@dataclass
class DupesTransport:
    """Where candidate files are read from: local stand-in or SSH host."""

    host: str | None
    root: str

    @property
    def is_local(self) -> bool:
        return self.host is None

    def target(self) -> Target:
        return Target(host=self.host, root=self.root)

    def display(self) -> str:
        if self.is_local:
            return self.root
        return f"{self.host}:{self.root}"


def _gb(n_bytes: int) -> float:
    return round(n_bytes / ZERO_GB, 3)


def normalize_month(month: str | None) -> str | None:
    if month is None:
        return None
    try:
        parsed = datetime.strptime(str(month), "%Y-%m")
    except ValueError as e:
        raise DupesError("month wants YYYY-MM") from e
    return f"{parsed.year:04d}-{parsed.month:02d}"


def twin_stem(filename: str) -> str:
    """Filename stem with copy-style suffixes stripped (``-1``, ``-theta``)."""
    stem = Path(filename).stem.lower()
    while True:
        trimmed = _TWIN_SUFFIX.sub("", stem)
        if trimmed == stem or not trimmed:
            return stem
        stem = trimmed


def twin_key(row: dict[str, Any] | sqlite3.Row) -> tuple[str, int, str, str]:
    """Sort key that puts likely twins next to each other inside a size group.

    Same twin stem first (shortest filename first, so ``frame-a.jpg`` leads
    ``frame-a-1.jpg``), then the plain name and path so the order is stable.
    """
    filename = row["filename"] or Path(row["relative_path"]).name
    return (
        twin_stem(filename),
        len(str(filename)),
        str(filename).lower(),
        row["relative_path"],
    )


def keeper_sort_key(row: dict[str, Any] | sqlite3.Row) -> tuple:
    """Rank rows so the first one is the canonical keeper.

    (1) referenced by a session, (2) earliest year folder (undated last),
    (3) shortest path, (4) alphabetical path, (5) source.
    """
    year = row["folder_year"]
    return (
        0 if row["session_ref"] else 1,
        9999 if year is None else int(year),
        len(row["relative_path"]),
        row["relative_path"],
        row["source"],
    )


def _row_month(row: sqlite3.Row | dict[str, Any]) -> str | None:
    return _month_label(row["folder_year_month"], row["folder_year"], row["folder"])


# ---------------------------------------------------------------------------
# Candidate pass (catalog only)
# ---------------------------------------------------------------------------

_ROW_COLUMNS = (
    "source, relative_path, filename, folder, folder_year, folder_month, "
    "folder_year_month, size_bytes, sha256, hashed_at, session_ref"
)


def _candidate_rows(
    conn: sqlite3.Connection, *, source: str | None
) -> list[sqlite3.Row]:
    clauses = ["is_stub = 0", LIVE_FILES, "size_bytes IS NOT NULL", "size_bytes > 0"]
    params: list[Any] = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    return conn.execute(
        f"SELECT {_ROW_COLUMNS} FROM files WHERE {' AND '.join(clauses)} "
        "ORDER BY size_bytes DESC, relative_path",
        params,
    ).fetchall()


def _file_entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "source": row["source"],
        "relative_path": row["relative_path"],
        "filename": row["filename"] or Path(row["relative_path"]).name,
        "folder": row["folder"] or "",
        "folder_month": _row_month(row),
        "size_bytes": int(row["size_bytes"] or 0),
        "sha256": row["sha256"],
        "hashed_at": row["hashed_at"],
        "session_ref": row["session_ref"],
    }


def find_candidates(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
) -> dict[str, Any]:
    """Group catalog files by identical size; unique sizes are skipped.

    Groups are built across the whole catalog (optionally one ``source``) so a
    copy that landed in another year is still seen; ``month`` narrows the
    returned groups to those with at least one file in that folder-month.
    """
    month_param = normalize_month(month)
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "scope": {"source": source, "month": month_param},
            "candidate_groups": 0,
            "candidate_files": 0,
            "candidates_hashed": 0,
            "candidates_pending": 0,
            "potential_reclaim_bytes": 0,
            "potential_reclaim_gb": 0.0,
            "groups": [],
        }

    conn = connect(db_path)
    try:
        by_size: dict[int, list[sqlite3.Row]] = {}
        for row in _candidate_rows(conn, source=source):
            by_size.setdefault(int(row["size_bytes"]), []).append(row)

        groups: list[dict[str, Any]] = []
        for size, rows in by_size.items():
            if len(rows) < 2:
                continue
            if month_param is not None and not any(
                _row_month(r) == month_param for r in rows
            ):
                continue
            ordered = sorted(rows, key=twin_key)
            files = [_file_entry(r) for r in ordered]
            hashed = sum(1 for f in files if f["sha256"])
            groups.append(
                {
                    "size_bytes": size,
                    "size_gb": _gb(size),
                    "copies": len(files),
                    "potential_reclaim_bytes": size * (len(files) - 1),
                    "potential_reclaim_gb": _gb(size * (len(files) - 1)),
                    "files_hashed": hashed,
                    "all_hashed": hashed == len(files),
                    "files": files,
                }
            )
        groups.sort(
            key=lambda g: (
                -g["potential_reclaim_bytes"],
                -g["size_bytes"],
                g["files"][0]["relative_path"],
            )
        )

        candidate_files = sum(g["copies"] for g in groups)
        hashed_total = sum(g["files_hashed"] for g in groups)
        potential = sum(g["potential_reclaim_bytes"] for g in groups)
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "scope": {"source": source, "month": month_param},
            "candidate_groups": len(groups),
            "candidate_files": candidate_files,
            "candidates_hashed": hashed_total,
            "candidates_pending": candidate_files - hashed_total,
            "potential_reclaim_bytes": potential,
            "potential_reclaim_gb": _gb(potential),
            "groups": groups,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Hash pass (local folder or SSH through nas_sync.py --hash)
# ---------------------------------------------------------------------------


def _source_root(
    conn: sqlite3.Connection,
    source: str,
    *,
    explicit_root: str | None,
) -> str | None:
    """Share root on the NAS for one catalog source (explicit or last scan)."""
    if explicit_root:
        return explicit_root.rstrip("/") or "/"
    row = conn.execute(
        "SELECT root_path FROM scan_runs "
        "WHERE source = ? AND root_path IS NOT NULL AND root_path NOT LIKE 'shard:%' "
        "ORDER BY started_at DESC, id DESC LIMIT 1",
        (source,),
    ).fetchone()
    if row and row["root_path"]:
        return str(row["root_path"]).rstrip("/") or "/"
    return None


def hash_candidates(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
    host: str | None = None,
    remote_root: str | None = None,
    local_root: str | None = None,
    python: str | None = None,
    batch_size: int = HASH_BATCH_SIZE,
    limit: int | None = None,
    order: str = "potential",
    hash_timeout: float = HASH_SSH_TIMEOUT,
) -> dict[str, Any]:
    """Stream-hash candidate files and store sha256 + hashed_at in the catalog.

    Reads one folder at a time.  Rows that already carry a sha256 are skipped,
    so an interrupted or repeated run resumes where it stopped.  The live size
    is checked against the catalog first; a mismatch is skipped, not hashed.

    ``order="potential"`` (default) takes whole same-size groups by
    potential reclaim bytes (size x extra copies) descending; ``--limit`` is
    applied between groups, so a batch may run a little past the limit to keep
    a group whole.  ``order="path"`` keeps the old alphabetical folder walk.
    """
    if batch_size < 1:
        raise DupesError("batch size must be one or more")
    if limit is not None and limit < 0:
        raise DupesError("limit must be zero or greater")
    if order not in HASH_ORDER_MODES:
        raise DupesError(
            f"unknown order {order!r}; choose from {', '.join(HASH_ORDER_MODES)}"
        )
    if hash_timeout <= 0:
        raise DupesError("hash timeout must be greater than zero seconds")
    month_param = normalize_month(month)
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise DupesError(
            f"catalog not initialized: {db_path} (run `photo catalog init`)"
        )

    local_mode = local_root is not None
    host_name = None if local_mode else resolve_host(host)
    python_bin = resolve_python(python)

    conn = connect(db_path)
    try:
        by_size: dict[int, list[sqlite3.Row]] = {}
        for row in _candidate_rows(conn, source=source):
            by_size.setdefault(int(row["size_bytes"]), []).append(row)
        candidate_groups = [rows for rows in by_size.values() if len(rows) >= 2]
        scoped = [
            row
            for rows in candidate_groups
            for row in rows
            if month_param is None or _row_month(row) == month_param
        ]

        pending_rows = [row for row in scoped if not row["sha256"]]
        already_hashed = len(scoped) - len(pending_rows)

        # Work units.  ``path`` keeps the old walk: each folder is its own unit
        # and the limit may stop mid-folder.  ``potential`` makes each unit a
        # whole same-size group, biggest potential reclaim first; the limit is
        # checked between groups so a batch never stops mid-group.
        pending_by_size: dict[int, list[sqlite3.Row]] = {}
        if order == "potential":
            for row in pending_rows:
                pending_by_size.setdefault(
                    int(row["size_bytes"] or 0), []
                ).append(row)
            ranked: list[tuple[int, int, str, int]] = []
            for size, rows in by_size.items():
                if len(rows) < 2 or size not in pending_by_size:
                    continue
                potential = size * (len(rows) - 1)
                first_path = min(str(r["relative_path"]) for r in rows)
                ranked.append((-potential, -size, first_path, size))
            ranked.sort()
            whole_groups = True
            work_groups: list[list[tuple[str, str, list[sqlite3.Row]]]] = []
            for *_, size in ranked:
                group_folders: dict[tuple[str, str], list[sqlite3.Row]] = {}
                for row in pending_by_size[size]:
                    key = (row["source"], row["folder"] or ".")
                    group_folders.setdefault(key, []).append(row)
                work_groups.append(
                    [
                        (
                            src,
                            folder,
                            sorted(
                                rows, key=lambda r: str(r["relative_path"])
                            ),
                        )
                        for (src, folder), rows in sorted(group_folders.items())
                    ]
                )
        else:
            whole_groups = False
            path_folders: dict[tuple[str, str], list[sqlite3.Row]] = {}
            for row in pending_rows:
                folder = row["folder"] or "."
                path_folders.setdefault((row["source"], folder), []).append(row)
            work_groups = [
                [(src, folder, rows)]
                for (src, folder), rows in sorted(path_folders.items())
            ]

        roots: dict[str, str] = {}
        listing_cache: dict[tuple[str, str], dict[str, Any]] = {}
        folder_results: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []
        hashed_count = 0
        hashed_bytes = 0
        stopped_early = False

        for group in work_groups:
            if stopped_early or (limit is not None and hashed_count >= limit):
                stopped_early = True
                break
            for src, folder, rows in group:
                if local_mode:
                    transport = DupesTransport(
                        host=None, root=str(Path(local_root).expanduser())
                    )
                else:
                    if src not in roots:
                        resolved = _source_root(
                            conn,
                            src,
                            explicit_root=remote_root,
                        )
                        if not resolved:
                            raise DupesError(
                                f"no share root known for source {src!r}: "
                                "pass --remote-root"
                            )
                        roots[src] = resolved
                    transport = DupesTransport(host=host_name, root=roots[src])

                remote_dir = (
                    transport.root if folder == "." else f"{transport.root}/{folder}"
                )
                target = transport.target()
                # Potential order can revisit a folder for several size groups;
                # list each folder once per run so a revisit costs no listing.
                listing = listing_cache.get((src, folder))
                if listing is None:
                    try:
                        listing = list_target(
                            target, remote_dir, python=python_bin
                        )
                    except SyncError as exc:
                        raise DupesError(str(exc)) from exc
                    listing_cache[(src, folder)] = listing

                folder_skipped: list[dict[str, str]] = []
                to_hash: list[tuple[str, sqlite3.Row]] = []
                for row in rows:
                    name = row["filename"] or Path(row["relative_path"]).name
                    entry = listing.get(name)
                    if entry is None:
                        detail = {
                            "source": src,
                            "relative_path": row["relative_path"],
                            "reason": "missing",
                        }
                        folder_skipped.append(detail)
                        skipped.append(detail)
                        continue
                    if int(entry[0]) != int(row["size_bytes"] or 0):
                        detail = {
                            "source": src,
                            "relative_path": row["relative_path"],
                            "reason": "size mismatch",
                        }
                        folder_skipped.append(detail)
                        skipped.append(detail)
                        continue
                    to_hash.append((name, row))

                folder_hashed = 0
                folder_bytes = 0
                remaining = (
                    None
                    if limit is None or whole_groups
                    else limit - hashed_count
                )
                if remaining is not None:
                    to_hash = to_hash[:remaining]

                for start in range(0, len(to_hash), batch_size):
                    batch = to_hash[start : start + batch_size]
                    names = [name for name, _ in batch]
                    try:
                        digests = hash_target(
                            target,
                            remote_dir,
                            names,
                            python=python_bin,
                            timeout=hash_timeout,
                        )
                    except SyncError as exc:
                        raise DupesError(str(exc)) from exc
                    now = utc_now_iso()
                    for name, row in batch:
                        digest = digests.get(name)
                        if not digest:
                            detail = {
                                "source": src,
                                "relative_path": row["relative_path"],
                                "reason": "hash failed or unreadable",
                            }
                            errors.append(detail)
                            continue
                        conn.execute(
                            "UPDATE files SET sha256 = ?, hashed_at = ?, "
                            "updated_at = ? WHERE source = ? AND relative_path = ?",
                            (digest, now, now, src, row["relative_path"]),
                        )
                        folder_hashed += 1
                        hashed_count += 1
                        folder_bytes += int(row["size_bytes"] or 0)
                        hashed_bytes += int(row["size_bytes"] or 0)
                conn.commit()
                folder_results.append(
                    {
                        "source": src,
                        "folder": folder,
                        "files_hashed": folder_hashed,
                        "bytes_hashed": folder_bytes,
                        "skipped": folder_skipped,
                    }
                )

        remaining_count = _pending_count(conn, scoped)

        groups_total = len(candidate_groups)
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "transport": {
                "mode": "local" if local_mode else "ssh",
                "host": host_name,
                "root": str(Path(local_root).expanduser())
                if local_mode
                else (next(iter(roots.values())) if roots else (remote_root or None)),
            },
            "scope": {"source": source, "month": month_param},
            "order": order,
            "candidate_groups": groups_total,
            "candidate_files": len(scoped),
            "already_hashed": already_hashed,
            "hashed": hashed_count,
            "hashed_bytes": hashed_bytes,
            "hashed_gb": _gb(hashed_bytes),
            "pending": remaining_count,
            "stopped_at_limit": bool(
                stopped_early
                or (limit is not None and hashed_count >= limit and remaining_count > 0)
            ),
            "folders": folder_results,
            "skipped": skipped,
            "errors": errors,
            "originals_touched": False,
        }
    finally:
        conn.close()


def _row_hashed(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    got = conn.execute(
        "SELECT sha256 FROM files WHERE source = ? AND relative_path = ?",
        (row["source"], row["relative_path"]),
    ).fetchone()
    return bool(got and got["sha256"])


def _pending_count(conn: sqlite3.Connection, scoped: list[sqlite3.Row]) -> int:
    """Rows in scope still missing a sha256 after the pass."""
    pending = 0
    for row in scoped:
        if not _row_hashed(conn, row):
            pending += 1
    return pending


# ---------------------------------------------------------------------------
# Report (same sha256 -> exact duplicate group, keeper, reclaim estimate)
# ---------------------------------------------------------------------------


def duplicate_report(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
) -> dict[str, Any]:
    """Exact-duplicate groups with a keeper and reclaim estimate per folder-month.

    Reclaimable bytes = file size x (copies - 1), attributed to the folder-month
    of each non-keeper copy.  Nothing is deleted; this is a report.
    """
    month_param = normalize_month(month)
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {
            "path": str(db_path),
            "initialized": False,
            "schema_version": None,
            "scope": {"source": source, "month": month_param},
            "keeper_rule": KEEPER_RULE,
            "generated_at": utc_now_iso(),
            "totals": _empty_report_totals(),
            "months": [],
            "groups": [],
        }

    conn = connect(db_path)
    try:
        candidates = find_candidates(db_path, source=source)
        clauses = [
            "is_stub = 0",
            LIVE_FILES,
            "sha256 IS NOT NULL",
            "sha256 != ''",
            "size_bytes > 0",
        ]
        params: list[Any] = []
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        rows = conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM files WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()

        by_digest: dict[tuple[str, int], list[sqlite3.Row]] = {}
        for row in rows:
            by_digest.setdefault((row["sha256"], int(row["size_bytes"])), []).append(
                row
            )

        groups: list[dict[str, Any]] = []
        month_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
        for (digest, size), members in by_digest.items():
            if len(members) < 2:
                continue
            if month_param is not None and not any(
                _row_month(r) == month_param for r in members
            ):
                continue
            ordered = sorted(members, key=keeper_sort_key)
            keeper = ordered[0]
            files: list[dict[str, Any]] = []
            for index, row in enumerate(ordered):
                entry = _file_entry(row)
                entry["role"] = "keeper" if index == 0 else "copy"
                files.append(entry)
                # A month label is not unique: 2014-03 can sit in 2014/2014-03
                # and 2014/2004/2004-03.  Key the rollup by (source, folder)
                # so one folder is never credited with another's copies.
                bucket_key = (
                    entry["source"],
                    entry["folder"],
                    entry["folder_month"] or UNKNOWN_MONTH,
                )
                bucket = month_buckets.setdefault(
                    bucket_key,
                    {"copies": 0, "groups": set(), "keeper_copies": 0},
                )
                bucket["groups"].add((digest, size))
                if index == 0:
                    bucket["keeper_copies"] += 1
                else:
                    bucket["copies"] += 1
            reclaimable = size * (len(ordered) - 1)
            groups.append(
                {
                    "sha256": digest,
                    "size_bytes": size,
                    "size_gb": _gb(size),
                    "copies": len(ordered),
                    "reclaimable_bytes": reclaimable,
                    "reclaimable_gb": _gb(reclaimable),
                    "keeper": {
                        "source": keeper["source"],
                        "relative_path": keeper["relative_path"],
                    },
                    "files": files,
                }
            )
        groups.sort(
            key=lambda g: (
                -g["reclaimable_bytes"],
                g["size_bytes"],
                g["keeper"]["relative_path"],
            )
        )

        months = [
            {
                "source": source_name,
                "folder": folder,
                "folder_month": label,
                "reclaimable_bytes": 0,
                "reclaimable_gb": 0.0,
                "reclaimable_copies": bucket["copies"],
                "keeper_copies": bucket["keeper_copies"],
                "groups": len(bucket["groups"]),
            }
            for (source_name, folder, label), bucket in month_buckets.items()
        ]
        # Attribute reclaimable bytes per (source, folder, folder-month) from
        # the non-keeper copies.  Matching on the month label alone merges
        # folders that share a label.
        month_bytes: dict[tuple[str, str, str], int] = {}
        for group in groups:
            for entry in group["files"]:
                if entry["role"] == "copy":
                    key = (
                        entry["source"],
                        entry.get("folder") or "",
                        entry["folder_month"] or UNKNOWN_MONTH,
                    )
                    month_bytes[key] = month_bytes.get(key, 0) + entry["size_bytes"]
        for entry in months:
            nbytes = month_bytes.get(
                (entry["source"], entry["folder"], entry["folder_month"]), 0
            )
            entry["reclaimable_bytes"] = nbytes
            entry["reclaimable_gb"] = _gb(nbytes)
        months.sort(
            key=lambda m: (
                -m["reclaimable_bytes"],
                m["folder_month"],
                m["source"],
                m["folder"],
            )
        )

        reclaimable_total = sum(g["reclaimable_bytes"] for g in groups)
        duplicate_copies = sum(g["copies"] - 1 for g in groups)
        totals = {
            "exact_groups": len(groups),
            "duplicate_copies": duplicate_copies,
            "reclaimable_bytes": reclaimable_total,
            "reclaimable_gb": _gb(reclaimable_total),
            "candidate_groups": candidates["candidate_groups"],
            "candidate_files": candidates["candidate_files"],
            "candidates_hashed": candidates["candidates_hashed"],
            "candidates_pending": candidates["candidates_pending"],
            "potential_reclaim_bytes": candidates["potential_reclaim_bytes"],
            "potential_reclaim_gb": candidates["potential_reclaim_gb"],
        }
        return {
            "path": str(db_path),
            "initialized": True,
            "schema_version": version,
            "scope": {"source": source, "month": month_param},
            "keeper_rule": KEEPER_RULE,
            "generated_at": utc_now_iso(),
            "totals": totals,
            "months": months,
            "groups": groups,
        }
    finally:
        conn.close()


def _empty_report_totals() -> dict[str, Any]:
    return {
        "exact_groups": 0,
        "duplicate_copies": 0,
        "reclaimable_bytes": 0,
        "reclaimable_gb": 0.0,
        "candidate_groups": 0,
        "candidate_files": 0,
        "candidates_hashed": 0,
        "candidates_pending": 0,
        "potential_reclaim_bytes": 0,
        "potential_reclaim_gb": 0.0,
    }


# ---------------------------------------------------------------------------
# Human / markdown formatters
# ---------------------------------------------------------------------------


def _mb(n_bytes: int) -> str:
    return f"{n_bytes / 1_000_000:.1f} MB"


def format_candidates_human(payload: dict[str, Any]) -> str:
    if not payload["initialized"]:
        return f"catalog:  {payload['path']}\ndupes:    not initialized (run `photo catalog init`)\n"
    lines = [
        f"catalog:  {payload['path']}",
        (
            f"candidates: {payload['candidate_groups']} size-groups, "
            f"{payload['candidate_files']} files, "
            f"hashed={payload['candidates_hashed']} "
            f"pending={payload['candidates_pending']}, "
            f"ceiling={payload['potential_reclaim_gb']:.2f} GB"
        ),
    ]
    if not payload["groups"]:
        lines.append("no same-size candidates in scope")
        return "\n".join(lines)
    for group in payload["groups"]:
        lines.append(
            f"  size {_mb(group['size_bytes'])} x {group['copies']} copies "
            f"(ceiling {group['potential_reclaim_bytes'] / 1_000_000:.1f} MB) "
            f"hashed={group['files_hashed']}/{group['copies']}"
        )
        for entry in group["files"]:
            mark = "h" if entry["sha256"] else " "
            lines.append(f"    [{mark}] {entry['source']}:{entry['relative_path']}")
    return "\n".join(lines)


def format_hash_human(payload: dict[str, Any]) -> str:
    transport = payload["transport"]
    where = (
        transport["root"] or ""
        if transport["mode"] == "local"
        else f"{transport['host']}:{transport['root'] or ''}"
    )
    lines = [
        f"catalog:  {payload['path']}",
        f"transport: {transport['mode']} {where}",
        (
            f"hashed:   {payload['hashed']} new ({payload['hashed_gb']:.2f} GB read), "
            f"{payload['already_hashed']} already done, "
            f"{payload['pending']} pending"
        ),
    ]
    for folder in payload["folders"]:
        extra = f" skipped={len(folder['skipped'])}" if folder["skipped"] else ""
        lines.append(
            f"  {folder['source']}:{folder['folder']}: hashed={folder['files_hashed']} "
            f"bytes={folder['bytes_hashed']}{extra}"
        )
    for item in payload["skipped"]:
        lines.append(f"  skipped {item['relative_path']}: {item['reason']}")
    for item in payload["errors"]:
        lines.append(f"  error {item['relative_path']}: {item['reason']}")
    lines.append("originals: untouched (read-only)")
    return "\n".join(lines)


def format_dupes_report_human(payload: dict[str, Any]) -> str:
    if not payload["initialized"]:
        return f"catalog:  {payload['path']}\ndupes:    not initialized (run `photo catalog init`)\n"
    totals = payload["totals"]
    lines = [
        f"catalog:  {payload['path']}",
        f"keeper:   {payload['keeper_rule']}",
        (
            f"exact:    {totals['exact_groups']} groups, "
            f"{totals['duplicate_copies']} extra copies, "
            f"reclaimable={totals['reclaimable_bytes']} bytes "
            f"({totals['reclaimable_gb']:.2f} GB)"
        ),
        (
            f"pending:  candidates hashed {totals['candidates_hashed']}/"
            f"{totals['candidate_files']}"
            + (
                f", {totals['candidates_pending']} still pending, ceiling="
                f"{totals['potential_reclaim_gb']:.2f} GB"
                if totals["candidates_pending"]
                else ", all hashed (ceiling confirmed)"
            )
        ),
        "per folder-month (reclaimable from extra copies):",
    ]
    if not payload["months"]:
        lines.append("  (none)")
    for entry in payload["months"]:
        lines.append(
            f"  {entry['source']}:{entry['folder']} ({entry['folder_month']}): "
            f"reclaimable={entry['reclaimable_bytes']} bytes "
            f"({entry['reclaimable_gb']:.2f} GB) copies={entry['reclaimable_copies']} "
            f"groups={entry['groups']}"
        )
    for group in payload["groups"]:
        lines.append(
            f"  dup {group['sha256'][:12]} size={group['size_bytes']} "
            f"copies={group['copies']} reclaimable={group['reclaimable_bytes']} bytes"
        )
        for entry in group["files"]:
            role = "KEEP" if entry["role"] == "keeper" else "copy"
            lines.append(f"    [{role}] {entry['source']}:{entry['relative_path']}")
    return "\n".join(lines)


def report_markdown(payload: dict[str, Any]) -> str:
    """Markdown report for the NAS control folder."""
    totals = payload["totals"]
    lines = [
        "# Exact-duplicate report (GSD-295)",
        "",
        f"- catalog: `{payload['path']}`",
        f"- generated: {payload['generated_at']}",
        (
            f"- scope: source={payload['scope']['source'] or '(all)'} "
            f"month={payload['scope']['month'] or '(all)'}"
        ),
        f"- keeper rule: {payload['keeper_rule']}",
        "",
        "## Totals",
        "",
        f"- exact-duplicate groups: {totals['exact_groups']}",
        f"- extra copies: {totals['duplicate_copies']}",
        (
            f"- reclaimable: {totals['reclaimable_bytes']} bytes "
            f"({totals['reclaimable_gb']:.2f} GB)"
        ),
        (
            f"- candidates hashed: {totals['candidates_hashed']}/"
            f"{totals['candidate_files']} (pending {totals['candidates_pending']}, "
            f"ceiling {totals['potential_reclaim_gb']:.2f} GB)"
        ),
        "",
        "## Reclaimable per folder-month",
        "",
        "| folder-month | source | folder | reclaimable bytes | GB | extra copies | groups |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in payload["months"]:
        lines.append(
            f"| {entry['folder_month']} | {entry['source']} | {entry['folder']} | "
            f"{entry['reclaimable_bytes']} | "
            f"{entry['reclaimable_gb']:.2f} | {entry['reclaimable_copies']} | {entry['groups']} |"
        )
    lines += [
        "",
        "## Exact-duplicate groups",
        "",
        "| sha256 | size bytes | copies | reclaimable bytes | keeper |",
        "| --- | --- | --- | --- | --- |",
    ]
    for group in payload["groups"]:
        keeper = group["keeper"]
        lines.append(
            f"| {group['sha256'][:16]} | {group['size_bytes']} | {group['copies']} | "
            f"{group['reclaimable_bytes']} | {keeper['source']}:{keeper['relative_path']} |"
        )
    lines.append("")
    lines.append("Nothing was deleted, moved, renamed or tagged.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Control-folder push (/volume1/Photo Archive/domestic-soul-sniper/dupes/)
# ---------------------------------------------------------------------------


def default_remote_root(cfg: UserConfig | None = None) -> str:
    cfg = cfg or load_config() or UserConfig()
    return cfg.dupes_remote_root or DEFAULT_DUPES_REMOTE_ROOT


def push_report(
    payload: dict[str, Any],
    *,
    host: str | None = None,
    remote_root: str | None = None,
    local_root: str | None = None,
) -> dict[str, Any]:
    """Write ``dupes-report.json`` and ``dupes-report.md`` to the control folder.

    Only the control folder is ever written.  With ``local_root`` the report is
    copied into a local directory instead (offline/testing).
    """
    if not payload.get("initialized"):
        raise DupesError("catalog not initialized; run `photo catalog init`")
    cfg = load_config() or UserConfig()
    json_text = json.dumps(payload, indent=2, sort_keys=False)
    md_text = report_markdown(payload)
    names = ("dupes-report.json", "dupes-report.md")

    if local_root is not None:
        dest_root = Path(local_root).expanduser()
        dest_root.mkdir(parents=True, exist_ok=True)
        (dest_root / names[0]).write_text(json_text, encoding="utf-8")
        (dest_root / names[1]).write_text(md_text, encoding="utf-8")
        return {
            "remote": False,
            "path": str(dest_root),
            "files": list(names),
        }

    host_name = resolve_host(host)
    root = (remote_root or default_remote_root(cfg)).rstrip("/") or "/"
    try:
        _ssh_run(host_name, f"mkdir -p {shlex_quote(root)}")
        with tempfile.TemporaryDirectory(prefix="dupes-report-") as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / names[0]).write_text(json_text, encoding="utf-8")
            (tmp_dir / names[1]).write_text(md_text, encoding="utf-8")
            for name in names:
                _rsync(f"{tmp_dir}/{name}", f"{host_name}:{root}/{name}")
    except SnapshotError as exc:
        raise DupesError(str(exc)) from exc
    return {
        "remote": True,
        "host": host_name,
        "path": f"{host_name}:{root}",
        "files": [f"{host_name}:{root}/{name}" for name in names],
    }


def shlex_quote(text: str) -> str:
    return shlex.quote(text)


# ---------------------------------------------------------------------------
# GSD-346: owner duplicate marking — per-copy keep/delete verdicts, twins,
# and the exportable delete manifest. Nothing here deletes anything.
# ---------------------------------------------------------------------------

_DUPE_ACTIONS = ("delete", "keep", "clear")


def mark_dupe(
    path: str | Path | None = None,
    *,
    source: str,
    relative_path: str,
    action: str,
    marked_at: str | None = None,
) -> dict[str, Any]:
    """Store the owner's verdict on one copy of a duplicate set.

    ``action``: ``delete`` (queue this copy for removal), ``keep``
    (this copy stays), or ``clear`` (undo either).  Every call stamps
    ``dupe_marked_at``, a clear included, so the newest verdict wins when
    catalogs merge and a newer clear is not overwritten by an older delete
    from the other machine.
    """
    word = str(action or "").strip().lower()
    if word not in _DUPE_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(_DUPE_ACTIONS)}")
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    src = str(source or "").strip()
    rel = str(relative_path or "").strip()
    if not src or not rel:
        raise ValueError("source and relative_path are required")
    stamp = marked_at or utc_now_iso()
    value = None if word == "clear" else word
    conn = connect(db_path)
    try:
        row = conn.execute(
            "UPDATE files SET dupe_action = ?, dupe_marked_at = ? "
            "WHERE source = ? AND relative_path = ? AND is_stub = 0",
            (value, stamp, src, rel),
        )
        if row.rowcount == 0:
            raise ValueError("path is not a catalog row")
        conn.commit()
    finally:
        conn.close()
    return {
        "source": src,
        "relative_path": rel,
        "dupe_action": value,
        "dupe_marked_at": stamp,
    }


def _twin_entry(row: sqlite3.Row) -> dict[str, Any]:
    def get(key, default=None):
        try:
            value = row[key]
        except (IndexError, KeyError):
            return default
        return default if value is None and default is not None else value

    return {
        "source": row["source"],
        "relative_path": row["relative_path"],
        "filename": row["filename"] or Path(row["relative_path"]).name,
        "folder": row["folder"] or "",
        "size_bytes": int(row["size_bytes"] or 0),
        "cull_state": get("cull_state"),
        "dupe_action": get("dupe_action"),
        "session_ref": get("session_ref"),
        "sha256": get("sha256"),
    }


def dupe_twins(
    path: str | Path | None = None,
    *,
    source: str,
    relative_path: str,
) -> dict[str, Any]:
    """Every identical copy of one file, ranked by the keeper rule.

    Returns the row plus its twins (the file itself first-listed among
    equals), each flagged ``suggested_keeper`` for the top-ranked copy.
    A file with no known fingerprint or no twins returns an empty twin list.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT source, relative_path, filename, folder, folder_year, "
            "size_bytes, sha256, cull_state, cull_marked_at, cull_mark_source, "
            "dupe_action, dupe_marked_at, session_ref "
            "FROM files WHERE source = ? AND relative_path = ? AND is_stub = 0",
            (source, relative_path),
        ).fetchone()
        if row is None:
            raise ValueError("path is not a catalog row")
        if not row["sha256"]:
            return {"file": _twin_entry(row), "twins": [], "no_fingerprint": True}
        twins = conn.execute(
            "SELECT source, relative_path, filename, folder, folder_year, "
            "size_bytes, sha256, cull_state, cull_marked_at, cull_mark_source, "
            "dupe_action, dupe_marked_at, session_ref "
            "FROM files WHERE sha256 = ? AND size_bytes = ? AND is_stub = 0",
            (row["sha256"], row["size_bytes"]),
        ).fetchall()
    finally:
        conn.close()
    entries = [dict(t) for t in twins]
    order = sorted(range(len(entries)), key=lambda i: keeper_sort_key(twins[i]))
    out = [_twin_entry(twins[i]) for i in order]
    for index, entry in enumerate(out):
        entry["suggested_keeper"] = index == 0
        entry["is_query_file"] = (
            entry["source"] == row["source"]
            and entry["relative_path"] == row["relative_path"]
        )
    return {
        "file": _twin_entry(row),
        "sha256": row["sha256"],
        "size_bytes": int(row["size_bytes"] or 0),
        "twins": out,
        "twin_count": len(out),
        "reclaimable_bytes": int(row["size_bytes"] or 0) * max(0, len(out) - 1),
    }


def delete_manifest(
    path: str | Path | None = None,
    *,
    source: str | None = None,
) -> dict[str, Any]:
    """The queued deletion list: every copy the owner marked ``delete``.

    Report-only. Reclaim bytes sum the marked copies; a group whose keeper
    is missing from the catalog does not lose its remaining copies.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ValueError("catalog is not initialized")
    clauses = ["dupe_action = 'delete'", "is_stub = 0", LIVE_FILES]
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(source)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"SELECT source, relative_path, filename, folder, folder_year, "
            f"size_bytes, sha256, cull_state, session_ref "
            f"FROM files WHERE {' AND '.join(clauses)} "
            f"ORDER BY source, relative_path",
            params,
        ).fetchall()
    finally:
        conn.close()
    files = [_twin_entry(row) for row in rows]
    total = sum(int(r["size_bytes"] or 0) for r in rows)
    return {
        "generated_at": utc_now_iso(),
        "scope": {"source": source},
        "files": files,
        "count": len(files),
        "reclaim_bytes": total,
        "reclaim_gb": round(total / 1_000_000_000, 2),
    }


def manifest_csv(manifest: dict[str, Any]) -> str:
    """CSV for the delete manifest: one line per marked copy."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["source", "relative_path", "size_bytes", "sha256", "cull_state", "session_ref"]
    )
    for entry in manifest["files"]:
        writer.writerow([
            entry["source"],
            entry["relative_path"],
            entry["size_bytes"],
            entry["sha256"],
            entry["cull_state"] or "",
            entry["session_ref"] or "",
        ])
    return buf.getvalue()


def twin_counts(
    path: str | Path | None = None,
    *,
    shas: list[str],
) -> dict[str, int]:
    """How many catalog files share each given sha256 (GSD-346 badges)."""
    wanted = [str(s) for s in shas if s]
    if not wanted:
        return {}
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        return {}
    conn = connect(db_path)
    try:
        placeholders = ", ".join("?" for _ in wanted)
        rows = conn.execute(
            f"SELECT sha256, COUNT(*) AS n FROM files "
            f"WHERE is_stub = 0 AND {LIVE_FILES} AND sha256 IN ({placeholders}) "
            "GROUP BY sha256",
            wanted,
        ).fetchall()
    finally:
        conn.close()
    return {str(r["sha256"]): int(r["n"]) for r in rows}
