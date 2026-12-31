"""GSD-345: gated dedupe reclaim — deletion manifests and a gated delete.

Four steps, one gate.  Nothing is deleted until a person approves a list.

``build_manifest``
    Read the exact-duplicate report for one folder-month (source + folder +
    month) and list only the extra copies: every group's keeper stays off the
    list.  The copy count and the byte total must match the report's
    folder-month row exactly, or the manifest is refused.  Writes one JSON
    manifest and stamps it with a ``list_sha256`` over its scope and entries,
    so approval binds to the exact list that was reviewed.

``dry_run_manifest``
    Print the list's file count and exact bytes, check that the entries still
    add up to the stored totals, and (when a catalog is given) that the
    catalog still agrees: every listed path is still a copy and never a
    group's keeper.  Deletes nothing and touches no network.

``approve_manifest``
    Stamp the owner's name, the time and the list hash on a manifest, signed
    with an HMAC keyed by a key file kept outside the manifest folder.  This
    is the owner review gate from the plan: the manifest carries no approval
    until a person runs it, and a hand-edited approval block has no valid
    signature, so the delete refuses it.

``delete_manifest``
    Refuses unless the manifest is approved and the confirm word is given, the
    list hash still matches the approved one, every entry is still a non-keeper
    copy in the catalog, and the totals match what the reviewer saw.  Deletes
    only the listed files under the share root: over SSH to the NAS with the
    account the SSH host points at, or a local stand-in folder for offline
    rehearsal and tests.  Every group keeper is recomputed from the catalog
    right before the run and is never deleted.

The wait between an approval and a delete (cooling-off for copies nobody has
reviewed) is an open owner call; pass ``min_age_hours`` to enforce one, and
the result records whether a wait was enforced.  The step after the delete is
``record_delete``: it reads a real delete result and marks exactly those
catalog rows gone (the v8 tombstone, ``gone_at`` / ``gone_reason``), so the
rows leave every total and duplicate group and the freed bytes land on the
scoreboard.  This module only ever removes files named on an approved
manifest, and only marks rows the delete result says it removed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import LIVE_FILES, _inspect, connect, default_catalog_path
from .dupes import (
    KEEPER_RULE,
    DupesError,
    _gb,
    _source_root,
    duplicate_report,
    keeper_sort_key,
    normalize_month,
)
from .paths import DEFAULT_RECLAIM_APPROVAL_KEY, DEFAULT_RECLAIM_MANIFESTS
from .remote_scan import resolve_host, resolve_python
from .snapshot import SnapshotError, _ssh_run

#: The word a real delete run must carry, after the list was approved.
RECLAIM_CONFIRM = "DELETE"
MANIFEST_KIND = "dedupe-reclaim-manifest"
MANIFEST_VERSION = 1

#: Files sent in one SSH delete round trip.  Keeps each request short and lets
#: a dropped link resume batch by batch.
REMOTE_DELETE_BATCH = 500
#: Seconds one delete request may take over SSH.
DELETE_SSH_TIMEOUT = 600

#: NAS-side deleter, stdlib only, shipped over SSH: every listed path is
#: checked against the share root, checked for its catalog size, and only then
#: unlinked.  One JSON line comes back per path; nothing else is printed.
_NAS_DELETE_SCRIPT = r"""
import json, os, sys

root = sys.argv[1] if len(sys.argv) > 1 else ""
root_real = os.path.realpath(root)


def one(rel, size):
    if not rel or os.path.isabs(rel) or ".." in rel.split("/"):
        return {"p": rel, "status": "refused", "error": "unsafe path"}
    full = os.path.join(root, rel)
    real = os.path.realpath(full)
    if real != root_real and not real.startswith(root_real + os.sep):
        return {"p": rel, "status": "refused", "error": "outside the share root"}
    if not os.path.isfile(full):
        return {"p": rel, "status": "missing"}
    try:
        st = os.stat(full)
    except OSError as exc:
        return {"p": rel, "status": "error", "error": str(exc)}
    if int(st.st_size) != int(size):
        return {"p": rel, "status": "size_mismatch", "size": int(st.st_size)}
    try:
        os.unlink(full)
    except OSError as exc:
        return {"p": rel, "status": "error", "error": str(exc)}
    return {"p": rel, "status": "deleted", "bytes": int(st.st_size)}


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        row = json.loads(line)
    except ValueError:
        continue
    print(json.dumps(one(str(row.get("p") or ""), row.get("s", -1))))
"""


class ReclaimError(Exception):
    """The reclaim manifest or the gated delete could not be built or run."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", str(text)).strip("-").lower()
    return cleaned or "x"


def _iso(ts: float | None) -> str:
    value = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(value, tz=UTC).isoformat(timespec="seconds")


def _parse_iso(text: str) -> float:
    try:
        parsed = datetime.fromisoformat(str(text))
    except ValueError as exc:
        raise ReclaimError(f"bad timestamp {text!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def manifest_id(source: str, folder: str, month: str) -> str:
    """Stable, readable file stem for one folder-month manifest."""
    return f"{month}-{_slug(source)}-{_slug(folder)}"


def list_sha256(manifest: dict[str, Any]) -> str:
    """Hash over the manifest's scope and every listed copy, keeper excluded.

    Approval binds to this hash: a re-generated list with one more or fewer
    copy, or a different path, size or fingerprint, hashes differently and the
    old approval no longer matches.
    """
    scope = manifest.get("scope") or {}
    entries = [
        [
            str(e.get("source") or ""),
            str(e.get("relative_path") or ""),
            int(e.get("size_bytes") or 0),
            str(e.get("sha256") or ""),
        ]
        for e in manifest.get("entries") or []
    ]
    entries.sort()
    body = json.dumps(
        {
            "scope": {
                "source": scope.get("source"),
                "folder": scope.get("folder"),
                "folder_month": scope.get("folder_month"),
            },
            "entries": entries,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def default_manifest_dir() -> Path:
    return DEFAULT_RECLAIM_MANIFESTS


# ---------------------------------------------------------------------------
# Owner-mark mode (GSD-346): the manifest comes from hand marks, not the
# auto keeper report — the owner chose which copy survives.
# ---------------------------------------------------------------------------

MANIFEST_MODE_MARKS = "from-marks"


def build_manifest_from_marks(
    path: str | Path | None = None,
    *,
    source: str | None = None,
    month: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Deletion manifest from the owner's ``dupe_action='delete'`` queue.

    Sets whose ONLY copies are queued (no survivor) are quarantined into
    ``blocked_sets`` and never enter the list — the owner must un-queue one
    copy (or mark a real keep) first.  The displayed keeper is the owner's
    ``keep``-marked copy when present, else the first survivor under the
    classic rule.  Downstream gates (approval, expected totals, catalog
    re-check) are identical to the report-built manifests.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ReclaimError(f"catalog not initialized: {db_path} (run `photo catalog init`)")
    month_param = normalize_month(month) if month else None

    clauses = ["dupe_action = 'delete'", "is_stub = 0", LIVE_FILES, "sha256 IS NOT NULL",
               "sha256 <> ''", "size_bytes > 0"]
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(str(source).strip())
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"SELECT source, relative_path, filename, folder, folder_year, "
            f"folder_month, folder_year_month, size_bytes, sha256 "
            f"FROM files WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        queued = [dict(r) for r in rows]
        month_filtered = []
        for row in queued:
            row["folder_month_label"] = month_label_from(row)
            if month_param is None or row["folder_month_label"] == month_param:
                month_filtered.append(row)
        groups: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = {}
        for row in month_filtered:
            key = (str(row["sha256"]), int(row["size_bytes"]))
            groups.setdefault(key, {"queued": [], "survivors": []})["queued"].append(row)
        for (sha, size) in list(groups):
            survivors = conn.execute(
                "SELECT source, relative_path, filename, folder, folder_year, "
                "folder_month, folder_year_month, size_bytes, sha256, "
                "COALESCE(dupe_action,'') AS dupe_action, "
                "COALESCE(session_ref,'') AS session_ref "
                "FROM files WHERE sha256 = ? AND size_bytes = ? AND is_stub = 0 "
                f"AND {LIVE_FILES} AND (dupe_action IS NULL OR dupe_action <> 'delete')",
                (sha, size),
            ).fetchall()
            groups[(sha, size)]["survivors"] = [dict(s) for s in survivors]
    finally:
        conn.close()

    entries: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    groups_touched: set[str] = set()
    for (sha, size), part in groups.items():
        survivors = part["survivors"]
        if not survivors:
            blocked.append({
                "sha256": sha,
                "size_bytes": size,
                "reason": "every copy is queued — mark one keep (or clear one delete) first",
                "queued": [{"source": str(r["source"]), "relative_path": str(r["relative_path"])}
                           for r in part["queued"]],
            })
            continue
        kept = [s for s in survivors if s.get("dupe_action") == "keep"]
        pool = kept or survivors
        keeper_row = sorted(pool, key=keeper_sort_key)[0]
        keeper = {"source": str(keeper_row["source"]),
                  "relative_path": str(keeper_row["relative_path"])}
        for row in part["queued"]:
            entries.append({
                "source": str(row["source"]),
                "relative_path": str(row["relative_path"]),
                "filename": str(row["filename"] or Path(str(row["relative_path"])).name),
                "folder": str(row["folder"] or ""),
                "folder_month": row["folder_month_label"],
                "size_bytes": int(row["size_bytes"]),
                "sha256": sha,
                "keeper": keeper,
            })
        groups_touched.add(sha)

    if not entries:
        raise ReclaimError(
            f"no queueable owner-marked copies remain "
            f"({len(blocked)} set(s) blocked for want of a survivor)"
            if blocked else "the owner delete queue is empty"
        )
    entries.sort(key=lambda e: (e["source"], e["relative_path"]))
    total_bytes = sum(e["size_bytes"] for e in entries)
    scope_source = str(source).strip() if source else "(all sources)"
    scope_month = month_param or "(all)"
    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "kind": MANIFEST_KIND,
        "mode": MANIFEST_MODE_MARKS,
        "manifest_id": f"{_slug(scope_month)}-{_slug(scope_source)}-owner-queue",
        "generated_at": _iso(now),
        "keeper_rule": "owner-marked survivor (keep mark first, else " + keeper_rule_short() + ")",
        "scope": {
            "source": scope_source,
            "folder": "(owner queue)",
            "folder_month": scope_month,
        },
        "totals": {
            "copies": len(entries),
            "bytes": total_bytes,
            "gb": _gb(total_bytes),
            "groups": len(groups_touched),
        },
        "report_totals": {
            "copies": len(entries),
            "bytes": total_bytes,
            "gb": _gb(total_bytes),
            "groups": len(groups_touched),
        },
        "blocked_sets": blocked,
        "approval": None,
        "entries": entries,
    }
    manifest["list_sha256"] = list_sha256(manifest)
    return manifest


def month_label_from(row: dict[str, Any]) -> str:
    from .catalog import _month_label

    return _month_label(row.get("folder_year_month"), row.get("folder_year"), row.get("folder")) or "unknown"


# ---------------------------------------------------------------------------
# Approval signature: a hand-edited manifest cannot forge a sign-off
# ---------------------------------------------------------------------------

#: Signed fields of the approval block.  The HMAC also covers ``list_sha256``,
#: so an approval cannot be moved to a different list.
_APPROVAL_FIELDS = ("approver", "approved_at", "note", "list_sha256", "copies", "bytes")


def approval_key_path(key_path: str | Path | None = None) -> Path:
    """Where the approval signing key lives (outside the manifest folder)."""
    if key_path is not None:
        return Path(key_path).expanduser()
    env = os.environ.get("DSS_RECLAIM_APPROVAL_KEY", "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_RECLAIM_APPROVAL_KEY


def _approval_key(key_path: str | Path | None = None, *, create: bool) -> bytes:
    path = approval_key_path(key_path)
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            try:
                key = bytes.fromhex(text)
            except ValueError as exc:
                raise ReclaimError(f"approval key is not valid hex: {path}") from exc
            if len(key) >= 16:
                return key
            raise ReclaimError(f"approval key is too short: {path}")
        raise ReclaimError(f"approval key is empty: {path}")
    if not create:
        raise ReclaimError(
            f"refusing to delete: approval key not found at {path}; "
            "cannot verify the sign-off"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _approval_key(key_path, create=False)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(key.hex() + "\n")
    return key


def _approval_signature(approval: dict[str, Any], key: bytes) -> str:
    payload = {name: approval.get(name) for name in _APPROVAL_FIELDS}
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hmac.new(key, body.encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 1. Build the manifest for one folder-month
# ---------------------------------------------------------------------------


def _pick_folder_month(
    report: dict[str, Any], source: str, folder: str | None, month: str
) -> tuple[str, dict[str, Any]]:
    """The one report folder-month row this manifest covers."""
    rows = [
        entry
        for entry in report.get("months") or []
        if entry["source"] == source
        and entry["folder_month"] == month
        and (folder is None or entry["folder"] == folder)
    ]
    if not rows:
        others = [
            entry
            for entry in report.get("months") or []
            if entry["source"] == source and entry["folder_month"] == month
        ]
        if folder is not None and others:
            options = ", ".join(sorted(entry["folder"] for entry in others))
            raise ReclaimError(
                f"no folder-month {source}:{folder} for {month}; known folders: {options}"
            )
        if len(others) > 1:
            options = ", ".join(sorted(entry["folder"] for entry in others))
            raise ReclaimError(
                f"{source} has several folders for {month}: {options}; "
                "pass --folder to pick one"
            )
        raise ReclaimError(
            f"no reclaimable duplicate copies in {source}:{folder or '*'} for {month}"
        )
    if len(rows) > 1:
        options = ", ".join(sorted(entry["folder"] for entry in rows))
        raise ReclaimError(
            f"{source} has several folders for {month}: {options}; "
            "pass --folder to pick one"
        )
    return rows[0]["folder"], rows[0]


def build_manifest(
    path: str | Path | None = None,
    *,
    source: str,
    month: str,
    folder: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Deletion manifest for one folder-month: extra copies only, keepers kept.

    Reads the exact-duplicate report and lists every non-keeper copy that sits
    in ``source``/``folder`` in ``month``.  Copy count and byte total must
    match the report's own folder-month row byte for byte, or the manifest is
    refused.  Nothing is deleted or moved; this only writes the list.
    """
    source_name = str(source or "").strip()
    if not source_name:
        raise ReclaimError("source is required")
    try:
        month_param = normalize_month(month)
    except DupesError as exc:
        raise ReclaimError(str(exc)) from exc
    if month_param is None:
        raise ReclaimError("month is required (YYYY-MM)")
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ReclaimError(f"catalog not initialized: {db_path} (run `photo catalog init`)")

    report = duplicate_report(db_path)
    folder_name, bucket = _pick_folder_month(report, source_name, folder, month_param)

    entries: list[dict[str, Any]] = []
    groups_touched: set[str] = set()
    for group in report["groups"]:
        for item in group["files"]:
            if item["role"] != "copy":
                continue
            if (
                item["source"] != source_name
                or item["folder"] != folder_name
                or item["folder_month"] != month_param
            ):
                continue
            keeper = dict(group["keeper"])
            if keeper["source"] == item["source"] and keeper["relative_path"] == item["relative_path"]:
                raise ReclaimError(
                    f"keeper listed as a copy: {item['relative_path']}; refusing to build"
                )
            entries.append(
                {
                    "source": item["source"],
                    "relative_path": item["relative_path"],
                    "filename": item["filename"],
                    "folder": item["folder"],
                    "folder_month": item["folder_month"],
                    "size_bytes": int(item["size_bytes"]),
                    "sha256": item["sha256"],
                    "keeper": keeper,
                }
            )
            groups_touched.add(group["sha256"])
    entries.sort(key=lambda e: (e["source"], e["relative_path"]))
    total_bytes = sum(e["size_bytes"] for e in entries)
    if not entries:
        raise ReclaimError(
            f"no reclaimable duplicate copies in {source_name}:{folder_name} ({month_param})"
        )

    expected_copies = int(bucket["reclaimable_copies"])
    expected_bytes = int(bucket["reclaimable_bytes"])
    if len(entries) != expected_copies or total_bytes != expected_bytes:
        raise ReclaimError(
            f"manifest does not match the report for {source_name}:{folder_name} "
            f"({month_param}): report {expected_copies} copies / {expected_bytes} bytes, "
            f"built {len(entries)} copies / {total_bytes} bytes"
        )

    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "kind": MANIFEST_KIND,
        "manifest_id": manifest_id(source_name, folder_name, month_param),
        "generated_at": _iso(now),
        "keeper_rule": KEEPER_RULE,
        "scope": {
            "source": source_name,
            "folder": folder_name,
            "folder_month": month_param,
        },
        "totals": {
            "copies": len(entries),
            "bytes": total_bytes,
            "gb": _gb(total_bytes),
            "groups": len(groups_touched),
        },
        "report_totals": {
            "copies": expected_copies,
            "bytes": expected_bytes,
            "gb": bucket["reclaimable_gb"],
            "groups": bucket["groups"],
        },
        "approval": None,
        "entries": entries,
    }
    manifest["list_sha256"] = list_sha256(manifest)
    return manifest


# ---------------------------------------------------------------------------
# Manifest files
# ---------------------------------------------------------------------------


def manifest_path(manifest: dict[str, Any], out_dir: str | Path | None = None) -> Path:
    directory = Path(out_dir).expanduser() if out_dir is not None else default_manifest_dir()
    return directory / f"{manifest['manifest_id']}.json"


def write_manifest(manifest: dict[str, Any], out_dir: str | Path | None = None) -> Path:
    """Write the manifest JSON and return its path (creates the folder).

    A rebuild archives the previous run's receipt (``.result-<stamp>.json``)
    so the new list starts unexecuted and old receipts stay on disk.
    """
    path = manifest_path(manifest, out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt = path.with_name(path.stem + ".result.json")
    if receipt.exists():
        try:
            stamp = datetime.fromtimestamp(
                receipt.stat().st_mtime, UTC
            ).strftime("%Y%m%dT%H%M%SZ")
            receipt.rename(receipt.with_name(f"{path.stem}.result-{stamp}.json"))
        except OSError:
            pass
    path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return path


def manifest_status(path: str | Path) -> dict[str, Any]:
    """Always-current state of one manifest, for the review UI.

    Reads what is on disk right now: does the list exist, is it approved
    (by whom, when), has it already been executed (result ledger), and what
    does it contain.  A manifest that was deleted or rebuilt reads as such.
    """
    p = Path(path).expanduser()
    out: dict[str, Any] = {"manifest_path": str(p), "exists": p.is_file()}
    if not p.is_file():
        return out
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out["error"] = f"unreadable manifest: {exc}"
        return out
    approval = manifest.get("approval") or None
    result_file = p.with_name(p.stem + ".result.json")
    result = None
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {"unreadable": True}
    out.update({
        "manifest_id": manifest.get("manifest_id"),
        "mode": manifest.get("mode"),
        "scope": manifest.get("scope"),
        "totals": manifest.get("totals"),
        "blocked_sets": manifest.get("blocked_sets") or [],
        "list_sha256": manifest.get("list_sha256"),
        "approved": bool(approval),
        "approval": approval,
        "executed": result is not None,
        "result": result,
        "entries": [
            {
                "source": e.get("source"),
                "relative_path": e.get("relative_path"),
                "size_bytes": int(e.get("size_bytes") or 0),
                "sha256": e.get("sha256"),
                "keeper": e.get("keeper"),
            }
            for e in manifest.get("entries") or []
        ],
    })
    return out


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Read one manifest and refuse it if the list changed since it was written."""
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise ReclaimError(f"manifest not found: {file_path}")
    try:
        manifest = json.loads(file_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ReclaimError(f"{file_path}: not valid JSON ({exc})") from exc
    if not isinstance(manifest, dict) or manifest.get("kind") != MANIFEST_KIND:
        raise ReclaimError(f"{file_path}: not a reclaim manifest")
    if int(manifest.get("version") or 0) != MANIFEST_VERSION:
        raise ReclaimError(
            f"{file_path}: manifest version {manifest.get('version')!r}, "
            f"expected {MANIFEST_VERSION}"
        )
    stored = str(manifest.get("list_sha256") or "")
    if not stored:
        raise ReclaimError(f"{file_path}: manifest has no list_sha256")
    if list_sha256(manifest) != stored:
        raise ReclaimError(
            f"{file_path}: the list changed after it was written; "
            "rebuild the manifest and review it again"
        )
    return manifest


def manifest_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    """The numbers a reviewer checks: counts, exact bytes, report match, approval."""
    entries = manifest.get("entries") or []
    listed_bytes = sum(int(e.get("size_bytes") or 0) for e in entries)
    totals = manifest.get("totals") or {}
    report_totals = manifest.get("report_totals") or {}
    approval = manifest.get("approval") or {}
    return {
        "manifest_id": manifest.get("manifest_id"),
        "scope": manifest.get("scope"),
        "copies": len(entries),
        "bytes": listed_bytes,
        "gb": _gb(listed_bytes),
        "groups": len({str(e.get("sha256") or "") for e in entries}),
        "totals_match_entries": (
            len(entries) == int(totals.get("copies") or 0)
            and listed_bytes == int(totals.get("bytes") or 0)
        ),
        "totals_match_report": (
            len(entries) == int(report_totals.get("copies") or 0)
            and listed_bytes == int(report_totals.get("bytes") or 0)
        ),
        "approved": bool(approval),
        "approval": approval or None,
        "list_sha256": manifest.get("list_sha256"),
    }


# ---------------------------------------------------------------------------
# 2. Dry run: numbers and catalog agreement, no deletion
# ---------------------------------------------------------------------------


def _group_rows(conn: sqlite3.Connection, sha256: str, size_bytes: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT source, relative_path, filename, folder, folder_year, folder_month, "
        "folder_year_month, size_bytes, sha256, hashed_at, session_ref "
        f"FROM files WHERE sha256 = ? AND size_bytes = ? AND is_stub = 0 AND {LIVE_FILES}",
        (sha256, size_bytes),
    ).fetchall()


def verify_against_catalog(
    manifest: dict[str, Any], path: str | Path | None = None
) -> dict[str, Any]:
    """Check every listed path is still a non-keeper copy in the catalog.

    Recomputes each group's keeper from the catalog as it stands now.  A
    listed path that vanished, changed fingerprint or size, or became its
    group's keeper is a problem, and a problem stops the run.
    """
    db_path = Path(path).expanduser() if path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ReclaimError(f"catalog not initialized: {db_path} (run `photo catalog init`)")
    entries = manifest.get("entries") or []
    listed = {(str(e["source"]), str(e["relative_path"])) for e in entries}
    problems: list[str] = []
    checked = 0
    conn = connect(db_path)
    try:
        if manifest.get("mode") == MANIFEST_MODE_MARKS:
            # Owner-mark mode: the auto keeper rule does not apply — the
            # owner's marks do.  Every listed row must still be queued, and
            # every touched set must still have an un-queued survivor.
            by_group: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for entry in entries:
                key = (str(entry.get("sha256") or ""), int(entry.get("size_bytes") or 0))
                by_group.setdefault(key, []).append(entry)
            for (sha256, size_bytes), group_entries in by_group.items():
                live = conn.execute(
                    "SELECT source, relative_path, COALESCE(dupe_action,'') AS dupe_action "
                    "FROM files WHERE sha256 = ? AND size_bytes = ? AND is_stub = 0",
                    (sha256, size_bytes),
                ).fetchall()
                actions = {(str(r["source"]), str(r["relative_path"])): str(r["dupe_action"])
                           for r in live}
                survivors = [k for k, v in actions.items() if v != "delete"]
                if not survivors:
                    problems.append(
                        f"sha {sha256[:12]}: no un-queued survivor remains for this set"
                    )
                for entry in group_entries:
                    checked += 1
                    key = (str(entry["source"]), str(entry["relative_path"]))
                    if key not in actions:
                        problems.append(
                            f"{entry['relative_path']}: catalog row is gone or its sha256/size changed"
                        )
                    elif actions[key] != "delete":
                        problems.append(
                            f"{entry['relative_path']}: no longer queued for deletion by the owner"
                        )
            return {"checked": checked, "problems": problems, "ok": not problems}
        by_group: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for entry in entries:
            key = (str(entry.get("sha256") or ""), int(entry.get("size_bytes") or 0))
            by_group.setdefault(key, []).append(entry)
        for (sha256, size_bytes), group_entries in by_group.items():
            rows = _group_rows(conn, sha256, size_bytes)
            paths_in_db = {(r["source"], r["relative_path"]) for r in rows}
            if not rows:
                for entry in group_entries:
                    problems.append(f"{entry['relative_path']}: no catalog row with that sha256 and size")
                continue
            ordered = sorted(rows, key=keeper_sort_key)
            keeper = ordered[0]
            keeper_key = (keeper["source"], keeper["relative_path"])
            if keeper_key in listed:
                problems.append(f"{keeper['relative_path']}: is the group keeper and cannot be deleted")
            for entry in group_entries:
                checked += 1
                key = (str(entry["source"]), str(entry["relative_path"]))
                if key not in paths_in_db:
                    problems.append(
                        f"{entry['relative_path']}: catalog row is gone or its sha256/size changed"
                    )
                elif key == keeper_key:
                    problems.append(
                        f"{entry['relative_path']}: is now the group keeper ({keeper_rule_short()})"
                    )
    finally:
        conn.close()
    return {"checked": checked, "problems": problems, "ok": not problems}


def keeper_rule_short() -> str:
    return "session reference, earliest year, shortest path, alphabetical"


def dry_run_manifest(
    manifest: dict[str, Any], *, db_path: str | Path | None = None
) -> dict[str, Any]:
    """Print-ready totals for a manifest: copies, exact bytes, catalog agreement.

    Deletes nothing.  When ``db_path`` is given the catalog is checked too, so
    a stale manifest is caught before a person reviews it.
    """
    summary = manifest_summary(manifest)
    catalog = None
    if db_path is not None:
        catalog = verify_against_catalog(manifest, db_path)
    problems: list[str] = []
    if not summary["totals_match_entries"]:
        problems.append("entries do not add up to the stored manifest totals")
    if not summary["totals_match_report"]:
        problems.append("entries do not add up to the report totals")
    if catalog is not None and not catalog["ok"]:
        problems.extend(catalog["problems"])
    entries = manifest.get("entries") or []
    return {
        "dry_run": True,
        "deleted": 0,
        "manifest_id": manifest.get("manifest_id"),
        "scope": manifest.get("scope"),
        "copies": summary["copies"],
        "bytes": summary["bytes"],
        "gb": summary["gb"],
        "groups": summary["groups"],
        "report_totals": manifest.get("report_totals"),
        "totals_match_report": summary["totals_match_report"],
        "totals_match_entries": summary["totals_match_entries"],
        "catalog": catalog,
        "problems": problems,
        "ok": not problems,
        "approved": summary["approved"],
        "approval": summary["approval"],
        "list_sha256": manifest.get("list_sha256"),
        "keeper_rule": manifest.get("keeper_rule") or KEEPER_RULE,
        "sample": [
            {
                "relative_path": e["relative_path"],
                "size_bytes": e["size_bytes"],
                "sha256": e["sha256"],
                "keeper": e.get("keeper"),
            }
            for e in entries[:10]
        ],
    }


# ---------------------------------------------------------------------------
# 3. Owner review gate
# ---------------------------------------------------------------------------


def approve_manifest(
    path: str | Path,
    *,
    approver: str,
    note: str | None = None,
    now: float | None = None,
    key_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record a person's approval of one manifest, bound to its list hash.

    Writes ``approval`` with the approver's name, the time and the list hash
    back into the manifest file, signed with an HMAC over those fields using a
    key file kept outside the manifest folder.  A hand-edited manifest that
    pastes in an approval block has no valid signature and the delete refuses.
    An approved list that is later rebuilt with a different set of copies has
    a different hash, so the old approval stops matching too.
    """
    name = str(approver or "").strip()
    if not name:
        raise ReclaimError("approver name is required: a person reviews the list")
    file_path = Path(path).expanduser()
    manifest = load_manifest(file_path)
    summary = manifest_summary(manifest)
    if not summary["totals_match_entries"] or not summary["totals_match_report"]:
        raise ReclaimError("refusing to approve: the manifest totals do not match the report")
    approval: dict[str, Any] = {
        "approver": name,
        "approved_at": _iso(now),
        "note": str(note or ""),
        "list_sha256": manifest["list_sha256"],
        "copies": summary["copies"],
        "bytes": summary["bytes"],
    }
    approval["signature"] = _approval_signature(approval, _approval_key(key_path, create=True))
    manifest["approval"] = approval
    file_path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# 4. Gated delete
# ---------------------------------------------------------------------------


def _check_approval(
    manifest: dict[str, Any], key_path: str | Path | None = None
) -> dict[str, Any]:
    approval = manifest.get("approval") or {}
    if not approval or not str(approval.get("approver") or "").strip():
        raise ReclaimError(
            "refusing to delete: the manifest has no owner approval; "
            "review it, then run `photo reclaim approve`"
        )
    if str(manifest.get("list_sha256") or "") != list_sha256(manifest):
        raise ReclaimError(
            "refusing to delete: the list changed after it was written; "
            "rebuild the manifest and review it again"
        )
    if str(approval.get("list_sha256") or "") != str(manifest.get("list_sha256") or ""):
        raise ReclaimError(
            "refusing to delete: the approval was given for a different list; "
            "review the manifest again"
        )
    signature = str(approval.get("signature") or "").strip()
    if not signature:
        raise ReclaimError(
            "refusing to delete: the approval is not signed; a hand-edited "
            "manifest is not a sign-off; run `photo reclaim approve`"
        )
    expected = _approval_signature(approval, _approval_key(key_path, create=False))
    if not hmac.compare_digest(signature, expected):
        raise ReclaimError(
            "refusing to delete: the approval signature does not match; "
            "a hand-edited manifest is not a sign-off; run `photo reclaim approve`"
        )
    return approval


def _check_expected(
    manifest: dict[str, Any], expected_files: int | None, expected_bytes: int | None
) -> None:
    entries = manifest.get("entries") or []
    count = len(entries)
    total = sum(int(e.get("size_bytes") or 0) for e in entries)
    if expected_files is not None and expected_files != count:
        raise ReclaimError(
            f"refusing to delete: list changed ({expected_files} copies reviewed, {count} now); "
            "review it again"
        )
    if expected_bytes is not None and expected_bytes != total:
        raise ReclaimError(
            f"refusing to delete: bytes changed ({expected_bytes} reviewed, {total} now); "
            "review it again"
        )


def _delete_path_safe(relative_path: str) -> bool:
    if not relative_path or relative_path.startswith("/"):
        return False
    parts = relative_path.split("/")
    return ".." not in parts and "." not in parts


def _delete_local(root: Path, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Local stand-in deleter: same rules as the NAS script, for tests/offline."""
    root_real = root.resolve()
    results: list[dict[str, Any]] = []
    for entry in entries:
        rel = str(entry["relative_path"])
        if not _delete_path_safe(rel):
            results.append({"p": rel, "status": "refused", "error": "unsafe path"})
            continue
        full = root_real / rel
        resolved = full.resolve()
        if resolved != root_real and root_real not in resolved.parents:
            results.append(
                {"p": rel, "status": "refused", "error": "outside the share root"}
            )
            continue
        if not full.is_file():
            results.append({"p": rel, "status": "missing"})
            continue
        size = full.stat().st_size
        if size != int(entry["size_bytes"]):
            results.append({"p": rel, "status": "size_mismatch", "size": size})
            continue
        try:
            full.unlink()
        except OSError as exc:
            results.append({"p": rel, "status": "error", "error": str(exc)})
            continue
        results.append({"p": rel, "status": "deleted", "bytes": size})
    return results


def _delete_remote(
    host: str, root: str, entries: list[dict[str, Any]], *, python: str
) -> list[dict[str, Any]]:
    """Delete over SSH with the NAS-side script; one round trip per batch."""
    results: list[dict[str, Any]] = []
    command = (
        f"{shlex.quote(python)} -c {shlex.quote(_NAS_DELETE_SCRIPT)} {shlex.quote(root)}"
    )
    for start in range(0, len(entries), REMOTE_DELETE_BATCH):
        batch = entries[start : start + REMOTE_DELETE_BATCH]
        payload = "".join(
            json.dumps({"p": e["relative_path"], "s": int(e["size_bytes"])}) + "\n"
            for e in batch
        )
        try:
            proc = _ssh_run(
                host,
                command,
                check=False,
                input_text=payload,
                timeout=DELETE_SSH_TIMEOUT,
            )
        except SnapshotError as exc:
            raise ReclaimError(str(exc)) from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit {proc.returncode}"
            raise ReclaimError(f"cannot delete on {host}:{root}: {reason}")
        seen: set[str] = set()
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ReclaimError(f"bad delete reply from {host}: {line[:200]!r}") from exc
            rel = str(row.get("p") or "")
            if rel:
                seen.add(rel)
                results.append(row)
        for entry in batch:
            if entry["relative_path"] not in seen:
                results.append(
                    {
                        "p": entry["relative_path"],
                        "status": "error",
                        "error": "no reply from the NAS for this path",
                    }
                )
    return results


def delete_manifest(
    manifest: dict[str, Any],
    *,
    confirm: str | None = None,
    db_path: str | Path | None = None,
    host: str | None = None,
    remote_root: str | None = None,
    local_root: str | None = None,
    python: str | None = None,
    expected_files: int | None = None,
    expected_bytes: int | None = None,
    min_age_hours: float | None = None,
    manifest_file: str | Path | None = None,
    now: float | None = None,
    key_path: str | Path | None = None,
) -> dict[str, Any]:
    """Delete exactly the copies on an approved manifest, under every gate.

    Gates, all checked before a single file is removed: owner approval bound
    to the list hash and signed by the approval key, the confirm word, the
    reviewed totals, an optional
    minimum wait after approval, and a catalog re-check that every listed path
    is still a non-keeper copy.  Then only the listed paths are unlinked under
    the share root: over SSH to the NAS, or inside ``local_root`` for offline
    rehearsal.  Keeper paths are recomputed from the catalog and can never be
    on the list.  Returns counts, exact bytes freed, and per-path outcomes.
    """
    approval = _check_approval(manifest, key_path=key_path)
    if confirm != RECLAIM_CONFIRM:
        raise ReclaimError(
            "refusing to delete: confirmation required "
            f"(review the dry run and the approval, then pass confirm='{RECLAIM_CONFIRM}')"
        )
    _check_expected(manifest, expected_files, expected_bytes)
    if manifest_file is not None:
        manifest_path = Path(manifest_file).expanduser()
        result_path = manifest_path.with_name(manifest_path.stem + ".result.json")
        if result_path.is_file():
            raise ReclaimError(
                "refusing to delete: this manifest already has a delete result; "
                "build a new list for another run"
            )
    now_ts = time.time() if now is None else float(now)
    approved_at = str(approval.get("approved_at") or "")
    cooling_off: dict[str, Any] = {
        "approved_at": approved_at or None,
        "min_age_hours": min_age_hours,
        "enforced": min_age_hours is not None,
        "note": "owner call: no wait set between approval and delete"
        if min_age_hours is None
        else "",
    }
    if min_age_hours is not None:
        if min_age_hours < 0:
            raise ReclaimError("min_age_hours cannot be negative")
        if not approved_at:
            raise ReclaimError("refusing to delete: approval has no timestamp")
        elapsed = now_ts - _parse_iso(approved_at)
        if elapsed < float(min_age_hours) * 3600:
            raise ReclaimError(
                f"refusing to delete: approval is {elapsed / 3600:.1f}h old, "
                f"{min_age_hours}h required"
            )

    catalog = verify_against_catalog(manifest, db_path)
    if not catalog["ok"]:
        raise ReclaimError(
            "refusing to delete: catalog disagrees with the manifest: "
            + "; ".join(catalog["problems"][:5])
        )

    entries = manifest.get("entries") or []
    if not entries:
        return {
            "dry_run": False,
            "manifest_id": manifest.get("manifest_id"),
            "scope": manifest.get("scope"),
            "approval": approval,
            "copies": 0,
            "bytes_freed": 0,
            "gb_freed": 0.0,
            "files_deleted": 0,
            "files_missing": 0,
            "files_size_mismatch": 0,
            "files_refused": 0,
            "errors": [],
            "deleted": [],
            "catalog": catalog,
            "cooling_off": cooling_off,
            "deleted_at": _iso(now_ts),
            "catalog_updated": False,
            "result_path": None,
            "transport": None,
        }

    source_name = str((manifest.get("scope") or {}).get("source") or "")
    conn = connect(db_path if db_path is not None else default_catalog_path())
    try:
        root = _source_root(conn, source_name, explicit_root=remote_root)
    finally:
        conn.close()
    if local_root is not None:
        transport = {
            "mode": "local",
            "host": None,
            "root": str(Path(local_root).expanduser()),
            "note": "local stand-in folder (offline rehearsal only; not the NAS)",
        }
        results = _delete_local(Path(local_root).expanduser(), entries)
    else:
        if not root:
            raise ReclaimError(
                f"no share root known for source {source_name!r}; pass --remote-root"
            )
        host_name = resolve_host(host)
        python_bin = resolve_python(python)
        transport = {
            "mode": "ssh",
            "host": host_name,
            "root": root,
            "python": python_bin,
        }
        results = _delete_remote(host_name, root, entries, python=python_bin)

    deleted: list[str] = []
    bytes_freed = 0
    missing = 0
    mismatched = 0
    refused = 0
    errors: list[dict[str, str]] = []
    for row in results:
        status = str(row.get("status") or "")
        rel = str(row.get("p") or "")
        if status == "deleted":
            deleted.append(rel)
            bytes_freed += int(row.get("bytes") or 0)
        elif status == "missing":
            missing += 1
        elif status == "size_mismatch":
            mismatched += 1
            errors.append(
                {
                    "relative_path": rel,
                    "error": f"size mismatch: catalog {_entry_size(entries, rel)}, "
                    f"file on disk {row.get('size')}",
                }
            )
        elif status == "refused":
            refused += 1
            errors.append({"relative_path": rel, "error": str(row.get("error") or "refused")})
        else:
            errors.append(
                {"relative_path": rel, "error": str(row.get("error") or status or "error")}
            )

    entry_by_path: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        entry_by_path.setdefault(str(entry.get("relative_path") or ""), []).append(entry)
    deleted_entries: list[dict[str, str]] = []
    for rel in deleted:
        matching = entry_by_path.get(rel) or []
        entry = matching.pop(0) if matching else {}
        deleted_entries.append(
            {
                "source": str(entry.get("source") or source_name),
                "relative_path": rel,
            }
        )

    result: dict[str, Any] = {
        "dry_run": False,
        "manifest_id": manifest.get("manifest_id"),
        "scope": manifest.get("scope"),
        "approval": approval,
        "copies": len(entries),
        "bytes_freed": bytes_freed,
        "gb_freed": _gb(bytes_freed),
        "files_deleted": len(deleted),
        "files_missing": missing,
        "files_size_mismatch": mismatched,
        "files_refused": refused,
        "errors": errors,
        "deleted": deleted,
        "deleted_entries": deleted_entries,
        "catalog": catalog,
        "cooling_off": cooling_off,
        "deleted_at": _iso(now_ts),
        "catalog_updated": False,
        "transport": transport,
        "result_path": None,
    }

    if manifest_file is not None:
        out = Path(manifest_file).expanduser()
        result_path = out.with_name(out.stem + ".result.json")
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        result["result_path"] = str(result_path)
    return result


def record_delete(
    manifest: dict[str, Any],
    result: dict[str, Any],
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Mark the catalog rows an approved delete removed as gone (GSD-345).

    The step after the delete.  Reads the delete result, and for exactly the
    paths it says it removed writes the v8 tombstone (``gone_at`` = the
    delete time, ``gone_reason`` = the manifest id) on the catalog row.  A
    tombstoned row stays in the table as a record but leaves every total,
    listing and duplicate group (``LIVE_FILES``), so the freed bytes show up
    in the catalog counts and on the scoreboard.

    Refuses an unapproved manifest, a dry-run result, a result from another
    manifest, or a path that is not an entry on the manifest.  Never removes
    a file, never touches a keeper, and never un-marks a row: a row that is
    already gone is counted and left as it was.
    """
    if manifest.get("approval") is None:
        raise ReclaimError("refusing to record: the manifest has no owner approval")
    if result.get("dry_run") is not False:
        raise ReclaimError("refusing to record: this is not a real delete result")
    if str(result.get("manifest_id") or "") != str(manifest.get("manifest_id") or ""):
        raise ReclaimError("refusing to record: the delete result is for another manifest")
    fallback_source = str((manifest.get("scope") or {}).get("source") or "")
    entries = {
        (
            str(entry.get("source") or fallback_source),
            str(entry.get("relative_path") or ""),
        ): entry
        for entry in (manifest.get("entries") or [])
    }
    deleted_rows: list[tuple[str, str]] = []
    if result.get("deleted_entries"):
        deleted_rows = [
            (str(row.get("source") or fallback_source), str(row.get("relative_path") or ""))
            for row in result.get("deleted_entries") or []
        ]
    else:
        for raw_path in result.get("deleted") or []:
            rel = str(raw_path)
            candidates = [key for key in entries if key[1] == rel]
            if fallback_source:
                candidates = [key for key in candidates if key[0] == fallback_source] or candidates
            if len(candidates) != 1:
                raise ReclaimError(
                    "refusing to record: legacy delete result has an ambiguous or unknown "
                    f"source for path {rel!r}"
                )
            deleted_rows.append(candidates[0])
    strangers = [f"{source}:{path}" for source, path in deleted_rows if (source, path) not in entries]
    if strangers:
        raise ReclaimError(
            f"refusing to record: {len(strangers)} deleted path(s) are not on the manifest "
            f"(first: {strangers[0]})"
        )
    db_path = Path(db_path).expanduser() if db_path is not None else default_catalog_path()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ReclaimError(f"catalog not initialized: {db_path} (run `photo catalog init`)")
    gone_at = str(result.get("deleted_at") or _iso(time.time()))
    gone_reason = str(manifest.get("manifest_id") or "")

    conn = connect(db_path)
    try:
        before = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN is_stub = 0 THEN size_bytes "
            f"ELSE 0 END), 0) AS b FROM files WHERE {LIVE_FILES}"
        ).fetchone()
        marked = 0
        already_gone = 0
        missing_rows = 0
        bytes_marked = 0
        kept_paths: list[str] = []
        for source, path in deleted_rows:
            row = conn.execute(
                "SELECT id, size_bytes, gone_at FROM files "
                "WHERE source = ? AND relative_path = ?",
                (source, path),
            ).fetchone()
            if row is None:
                missing_rows += 1
                continue
            if row["gone_at"] is not None:
                already_gone += 1
                continue
            conn.execute(
                "UPDATE files SET gone_at = ?, gone_reason = ? "
                "WHERE id = ? AND gone_at IS NULL",
                (gone_at, gone_reason, row["id"]),
            )
            marked += 1
            bytes_marked += int(row["size_bytes"] or 0)
            kept_paths.append(path)
        after = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN is_stub = 0 THEN size_bytes "
            f"ELSE 0 END), 0) AS b FROM files WHERE {LIVE_FILES}"
        ).fetchone()
        conn.commit()
    finally:
        conn.close()

    return {
        "manifest_id": gone_reason,
        "scope": manifest.get("scope"),
        "deleted_paths": len(deleted_rows),
        "marked": marked,
        "already_gone": already_gone,
        "missing_rows": missing_rows,
        "bytes_marked": bytes_marked,
        "gb_marked": _gb(bytes_marked),
        "gone_at": gone_at,
        "gone_reason": gone_reason,
        "delete_errors": len(result.get("errors") or []),
        "matches_result": marked == int(result.get("files_deleted") or 0)
        and already_gone == 0
        and missing_rows == 0,
        "live_files_before": int(before["n"]),
        "live_bytes_before": int(before["b"]),
        "live_files_after": int(after["n"]),
        "live_bytes_after": int(after["b"]),
        "live_bytes_freed": int(before["b"]) - int(after["b"]),
        "paths_recorded": kept_paths,
    }


def _entry_size(entries: list[dict[str, Any]], relative_path: str) -> int:
    for entry in entries:
        if entry.get("relative_path") == relative_path:
            return int(entry.get("size_bytes") or 0)
    return 0


# ---------------------------------------------------------------------------
# Human formatters
# ---------------------------------------------------------------------------


def format_manifest_human(manifest: dict[str, Any]) -> str:
    summary = manifest_summary(manifest)
    totals = manifest.get("totals") or {}
    scope = manifest.get("scope") or {}
    lines = [
        f"manifest: {manifest.get('manifest_id')}",
        (
            f"scope:    {scope.get('source')}:{scope.get('folder')} "
            f"({scope.get('folder_month')})"
        ),
        (
            f"copies:   {summary['copies']} files, {summary['bytes']} bytes "
            f"({summary['gb']:.2f} GB), {summary['groups']} groups"
        ),
        (
            f"report:   {totals.get('copies')} copies, {totals.get('bytes')} bytes "
            f"-> totals match report = {summary['totals_match_report']}"
        ),
        f"keeper:   {manifest.get('keeper_rule')}",
        f"approval: {'approved by ' + summary['approval']['approver'] if summary['approved'] else 'none yet'}",
        f"list_sha: {manifest.get('list_sha256')}",
        "nothing was deleted; this is a list",
    ]
    for entry in (manifest.get("entries") or [])[:10]:
        lines.append(
            f"  copy  {entry['relative_path']} bytes={entry['size_bytes']} "
            f"keeper={entry['keeper']['relative_path']}"
        )
    if summary["copies"] > 10:
        lines.append(f"  ... {summary['copies'] - 10} more copies")
    return "\n".join(lines)


def format_dry_run_human(payload: dict[str, Any]) -> str:
    scope = payload.get("scope") or {}
    lines = [
        (
            f"dry run: {payload.get('manifest_id')} "
            f"({scope.get('source')}:{scope.get('folder')} {scope.get('folder_month')})"
        ),
        (
            f"copies:  {payload['copies']} files, {payload['bytes']} bytes "
            f"({payload['gb']:.2f} GB), {payload['groups']} groups"
        ),
        f"report:  totals match = {payload['totals_match_report']}",
        f"approved: {payload['approved']}",
        "deleted: 0 (dry run)",
    ]
    if payload.get("catalog") is not None:
        lines.append(
            f"catalog: checked={payload['catalog']['checked']} "
            f"problems={len(payload['catalog']['problems'])}"
        )
    for problem in payload.get("problems") or []:
        lines.append(f"problem: {problem}")
    return "\n".join(lines)


def format_delete_human(result: dict[str, Any]) -> str:
    lines = [
        (
            f"deleted: files={result['files_deleted']} bytes={result['bytes_freed']} "
            f"({result['gb_freed']:.2f} GB)"
        ),
        (
            f"other:   missing={result['files_missing']} "
            f"size_mismatch={result['files_size_mismatch']} refused={result['files_refused']} "
            f"errors={len(result['errors'])}"
        ),
    ]
    transport = result.get("transport") or {}
    if transport:
        where = transport.get("root") or ""
        if transport.get("mode") == "ssh":
            where = f"{transport.get('host')}:{where}"
        else:
            where = f"{where} (local stand-in)"
        lines.append(f"where:   {where}")
    if result.get("result_path"):
        lines.append(f"result:  {result['result_path']}")
    for item in result.get("errors") or []:
        lines.append(f"  error {item.get('relative_path')}: {item.get('error')}")
    return "\n".join(lines)


def format_record_human(result: dict[str, Any]) -> str:
    lines = [
        (
            f"marked gone: rows={result['marked']} bytes={result['bytes_marked']} "
            f"({result['gb_marked']:.2f} GB)"
        ),
        (
            f"other:       already_gone={result['already_gone']} "
            f"missing_rows={result['missing_rows']} deleted_paths={result['deleted_paths']}"
        ),
        (
            f"live:        files {result['live_files_before']} -> {result['live_files_after']} "
            f"bytes freed={result['live_bytes_freed']} "
            f"({result['live_bytes_freed'] / 1_000_000_000:.2f} GB)"
        ),
        f"gone_at:     {result['gone_at']}  reason={result['gone_reason']}",
        f"matches result: {result['matches_result']}",
    ]
    return "\n".join(lines)
