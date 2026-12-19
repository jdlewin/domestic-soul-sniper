"""Import-time RAW backup to the canonical NAS tree, plus the eviction gate (GSD-311).

Every copied session gets two copies of its RAW set the moment its import
finishes: the local ``raw/`` folder and the canonical NAS tree::

    <nas_archive_root>/YYYY/YYYY-MM-DD-slug/raw/

mirroring the local layout.  The NAS copy is the canonical master the session
references from then on, and ``session.yaml`` records where both copies live.

Transfer and verification reuse the GSD-303 machinery in ``sync.py``: per-file
rsync over SSH with ``--partial`` so a stopped run resumes at file granularity,
the shipped ``nas_sync.py`` helper for listing and hashing, and a per-file
manifest so a second run on the same set does nothing.  Every NAS copy is then
checked against the sha256 recorded in ``session.yaml``.  A missing or
mismatched file fails the backup loudly and leaves the local copies untouched.

Offline: if the NAS does not answer at import, the import still succeeds and
``session.yaml`` records the backup as ``pending``.  A later ``photo sync push``
runs the same push and the same verification to clear it; a pending backup is
never silently dropped.

Eviction: local RAW copies may only be removed after a verified backup, and the
gate re-checks the sha256 of every NAS copy before anything is removed.  Each
removal is written to ``logs/eviction.log``.  The NAS copy is never touched.

Safety: card and NAS originals are read-only sources.  The only NAS writes are
the new canonical session tree this module creates (``raw/`` under the session
directory), nothing else.  Local writes are limited to the session's own
``session.yaml``, ``logs/`` and (on eviction) its ``raw/`` folder.
"""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import UserConfig, load_config
from .session import RAW_DIR, Session, save_session
from .snapshot import SnapshotError, _rsync
from .sync import (
    PUSH,
    RSYNC_FLAGS,
    SyncError,
    Target,
    _ensure_dirs,
    _same_mtime,
    _set_base,
    hash_target,
    list_target,
)

STATUS_VERIFIED = "verified"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

#: Appended per backup run: what was pushed, skipped, verified, or failed.
BACKUP_LOG = "raw-backup.log"
#: Appended per eviction run: one line per removed local RAW copy.
EVICTION_LOG = "eviction.log"

#: Quick reachability probe.  A sleeping NAS must not hang an import, so the
#: probe gives up in seconds and the backup is recorded as pending instead.
PROBE_TIMEOUT = 3
PROBE_WAIT = 6


class BackupError(Exception):
    """The backup could not be planned or run (bad config, no target)."""


class EvictionRefused(Exception):
    """Local RAW copies may not be removed until the NAS copy is re-verified."""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _append_log(session: Session, lines: list[str], name: str = BACKUP_LOG) -> None:
    logs_dir = session.logs_dir()
    logs_dir.mkdir(parents=True, exist_ok=True)
    with (logs_dir / name).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def canonical_nas_rel(session: Session) -> str:
    """Canonical session-relative NAS path of the RAW tree: ``YYYY/<dir>/raw``."""
    year = (session.date or "")[:4] or "unknown"
    return f"{year}/{session.root().name}/{RAW_DIR}"


# ---------------------------------------------------------------------------
# Target resolution and the offline probe
# ---------------------------------------------------------------------------


def _probe_host(
    host: str, *, timeout: int = PROBE_TIMEOUT, wait: int = PROBE_WAIT
) -> str | None:
    """Return ``None`` when the NAS answers, else a short reason string."""
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "ConnectionAttempts=1",
        host,
        "true",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=wait, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return detail[-1] if detail else f"exit {proc.returncode}"
    return None


def resolve_target(
    cfg: UserConfig,
    *,
    root: str | Path | None = None,
    host: str | None = None,
    remote_root: str | None = None,
) -> Target:
    """Where the canonical RAW tree lives: SSH host, or a local stand-in folder."""
    if root is not None and str(root).strip():
        return Target(host=None, root=str(Path(root).expanduser().resolve()))
    local_root = (cfg.nas_archive_local_root or "").strip()
    if local_root:
        return Target(host=None, root=str(Path(local_root).expanduser().resolve()))
    resolved_host = host or cfg.nas_host
    if not resolved_host:
        raise BackupError("no NAS host configured (config nas_host or --host)")
    return Target(
        host=resolved_host,
        root=remote_root or cfg.nas_archive_root or cfg.sync_remote_root,
    )


# ---------------------------------------------------------------------------
# Provenance block helpers
# ---------------------------------------------------------------------------


def _base_block(session: Session) -> dict[str, Any]:
    """The fields a provenance block keeps across runs (eviction record included)."""
    prev = session.raw_backup or {}
    block: dict[str, Any] = {}
    if "local_evicted" in prev:
        block["local_evicted"] = prev["local_evicted"]
    return block


def _write_block(session: Session, entry: dict[str, Any]) -> None:
    session.raw_backup = entry
    save_session(session)


def _record_pending(
    session: Session,
    target: Target,
    error: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    rel_path = canonical_nas_rel(session)
    nas = target.display_path(f"{target.session_dir(session)}/{RAW_DIR}")
    if dry_run:
        return {
            "status": STATUS_PENDING,
            "pending": True,
            "ok": False,
            "dry_run": True,
            "pushed": [],
            "skipped": 0,
            "verified": 0,
            "errors": [{"path": "raw/", "detail": error}],
            "error": error,
            "nas": nas,
            "nas_relative": rel_path,
        }
    entry = _base_block(session)
    entry.update(
        {
            "status": STATUS_PENDING,
            "verified": False,
            "backed_up_at": None,
            "local": RAW_DIR,
            "nas_relative": rel_path,
            "nas": nas,
            "host": target.host,
            "root": target.root,
            "error": error,
        }
    )
    _write_block(session, entry)
    _append_log(
        session,
        [f"[{_now_iso()}] raw-backup pending nas={nas} error={error}"],
    )
    return {
        "status": STATUS_PENDING,
        "pending": True,
        "ok": False,
        "dry_run": False,
        "pushed": [],
        "skipped": 0,
        "verified": 0,
        "errors": [{"path": "raw/", "detail": error}],
        "error": error,
        "nas": nas,
        "nas_relative": rel_path,
    }


def _record_failure(
    session: Session,
    target: Target,
    error: str,
    *,
    pushed: list[str],
    skipped: int,
    verified: int,
    errors: list[dict[str, str]],
) -> dict[str, Any]:
    rel_path = canonical_nas_rel(session)
    nas = target.display_path(f"{target.session_dir(session)}/{RAW_DIR}")
    entry = _base_block(session)
    entry.update(
        {
            "status": STATUS_FAILED,
            "verified": False,
            "backed_up_at": None,
            "local": RAW_DIR,
            "nas_relative": rel_path,
            "nas": nas,
            "host": target.host,
            "root": target.root,
            "files": len(session.checksums),
            "verified_files": verified,
            "error": error,
        }
    )
    _write_block(session, entry)
    lines = [f"[{_now_iso()}] raw-backup FAILED nas={nas} error={error}"]
    for item in errors:
        lines.append(f"  error    {item['path']}: {item['detail']}")
    lines.append(
        f"  summary: pushed={len(pushed)} skipped={skipped} verified={verified} failed=1"
    )
    _append_log(session, lines)
    return {
        "status": STATUS_FAILED,
        "pending": False,
        "ok": False,
        "dry_run": False,
        "pushed": pushed,
        "skipped": skipped,
        "verified": verified,
        "errors": errors or [{"path": "raw/", "detail": error}],
        "error": error,
        "nas": nas,
        "nas_relative": rel_path,
    }


# ---------------------------------------------------------------------------
# The backup run
# ---------------------------------------------------------------------------


def _local_raw_files(session: Session) -> list[Path]:
    """Local RAW copies of a copied session, sorted by name."""
    if session.source_mode == "referenced":
        return []
    return [p for p in session.list_raws() if p.is_file()]


def _run_backup(
    session: Session,
    target: Target,
    python: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    raws = _local_raw_files(session)
    if not raws:
        return {
            "status": STATUS_SKIPPED,
            "pending": False,
            "ok": True,
            "dry_run": dry_run,
            "pushed": [],
            "skipped": 0,
            "verified": 0,
            "errors": [],
            "error": None,
            "reason": "no local raw/ files to back up",
            "nas": target.display_path(f"{target.session_dir(session)}/{RAW_DIR}"),
            "nas_relative": canonical_nas_rel(session),
        }

    # Fast reachability probe: a sleeping NAS turns into pending, never a hang.
    if not target.is_local:
        unreachable = _probe_host(str(target.host))
        if unreachable is not None:
            return _record_pending(
                session, target, f"NAS unreachable: {unreachable}", dry_run=dry_run
            )

    expected: dict[str, str] = {}
    missing: list[str] = []
    for raw in raws:
        sha = session.checksums.get(raw.name)
        if not sha:
            missing.append(raw.name)
        else:
            expected[f"{RAW_DIR}/{raw.name}"] = sha
    if missing:
        return _record_failure(
            session,
            target,
            "session.yaml has no sha256 checksum for: " + ", ".join(sorted(missing)),
            pushed=[],
            skipped=0,
            verified=0,
            errors=[{"path": f"{RAW_DIR}/{name}", "detail": "no checksum in session.yaml"} for name in sorted(missing)],
        )

    remote_dir = target.session_dir(session)
    rel_path = canonical_nas_rel(session)
    nas = target.display_path(f"{remote_dir}/{RAW_DIR}")

    try:
        remote_files = list_target(target, remote_dir, python=python)
    except SyncError as exc:
        return _record_pending(session, target, f"NAS unreachable: {exc}", dry_run=dry_run)

    manifest: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in ((session.sync or {}).get("manifest") or {}).items()
        if isinstance(v, dict)
    }

    # A file already on the NAS whose recorded base still matches both sides is
    # skipped: a second run on the same set does nothing.
    already: list[str] = []
    to_push: list[str] = []
    for rel in sorted(expected):
        local_path = session.raw_dir() / Path(rel).name
        size = local_path.stat().st_size
        entry = manifest.get(rel) or {}
        remote = remote_files.get(rel)
        unchanged = (
            remote is not None
            and entry.get("sha256") == expected[rel]
            and entry.get("size") == size
            and _same_mtime(entry.get("remote_mtime"), remote[1])
        )
        if unchanged:
            already.append(rel)
        else:
            to_push.append(rel)

    if dry_run:
        return {
            "status": "dry-run",
            "pending": False,
            "ok": True,
            "dry_run": True,
            "pushed": to_push,
            "skipped": len(already),
            "verified": 0,
            "errors": [],
            "error": None,
            "nas": nas,
            "nas_relative": rel_path,
        }

    errors: list[dict[str, str]] = []
    pushed: list[str] = []
    if to_push:
        try:
            _ensure_dirs(target, remote_dir, {RAW_DIR})
        except SnapshotError as exc:
            return _record_failure(
                session,
                target,
                f"cannot create {nas}: {exc}",
                pushed=[],
                skipped=len(already),
                verified=len(already),
                errors=[{"path": f"{RAW_DIR}/", "detail": str(exc)}],
            )
        for rel in to_push:
            local_path = session.raw_dir() / Path(rel).name
            dest = f"{remote_dir}/{rel}"
            try:
                if target.is_local:
                    _rsync(str(local_path), str(dest), extra=RSYNC_FLAGS)
                else:
                    _rsync(str(local_path), f"{target.host}:{dest}", extra=RSYNC_FLAGS)
            except SnapshotError as exc:
                errors.append({"path": rel, "detail": f"rsync failed: {exc}"})
                continue
            pushed.append(rel)

    # Verify every NAS copy against the session.yaml checksum.  Files skipped
    # by the manifest check are already recorded against the same checksum.
    need_hash = [rel for rel in sorted(expected) if rel not in already]
    actual: dict[str, str] = {}
    if need_hash:
        try:
            actual = hash_target(target, remote_dir, need_hash, python=python)
        except SyncError as exc:
            return _record_failure(
                session,
                target,
                f"cannot verify NAS copies: {exc}",
                pushed=pushed,
                skipped=len(already),
                verified=len(already),
                errors=[{"path": f"{RAW_DIR}/", "detail": str(exc)}],
            )

    verified = len(already)
    for rel in need_hash:
        want = expected[rel]
        got = actual.get(rel)
        if got is None:
            errors.append({"path": rel, "detail": "missing on the NAS after push"})
        elif got != want:
            errors.append(
                {
                    "path": rel,
                    "detail": (
                        f"checksum mismatch: session.yaml {want[:12]}…, NAS {got[:12]}…"
                    ),
                }
            )
        else:
            verified += 1

    if errors or verified != len(expected):
        detail = "; ".join(f"{e['path']}: {e['detail']}" for e in errors[:5])
        if not detail:
            detail = f"verified {verified} of {len(expected)} files"
        return _record_failure(
            session,
            target,
            f"NAS verification failed: {detail}",
            pushed=pushed,
            skipped=len(already),
            verified=verified,
            errors=errors,
        )

    now = _now_iso()
    local_files = {
        rel: (
            (session.raw_dir() / Path(rel).name).stat().st_size,
            round((session.raw_dir() / Path(rel).name).stat().st_mtime, 3),
        )
        for rel in expected
    }
    # Record what the far side really carries for size and mtime (rsync keeps
    # whole seconds only), so the next run recognises the files and moves
    # nothing.
    try:
        fresh_remote = list_target(target, remote_dir, python=python)
    except SyncError:
        fresh_remote = remote_files
    for rel in sorted(expected):
        _set_base(
            manifest,
            rel,
            expected[rel],
            local_files=local_files,
            remote_files=remote_files,
            now=now,
            direction=PUSH,
        )
        actual_remote = fresh_remote.get(rel)
        if actual_remote is not None:
            manifest[rel]["size"] = actual_remote[0]
            manifest[rel]["remote_mtime"] = actual_remote[1]
    sync_block = dict(session.sync or {})
    sync_block.setdefault("host", target.host)
    sync_block.setdefault("remote_root", target.root)
    sync_block.setdefault("remote_path", remote_dir)
    sync_block["manifest"] = manifest
    session.sync = sync_block

    entry = _base_block(session)
    entry.update(
        {
            "status": STATUS_VERIFIED,
            "verified": True,
            "backed_up_at": now,
            "local": RAW_DIR,
            "nas_relative": rel_path,
            "nas": nas,
            "host": target.host,
            "root": target.root,
            "files": len(expected),
            "verified_files": verified,
            "error": None,
        }
    )
    _write_block(session, entry)

    lines = [f"[{now}] raw-backup verified nas={nas} files={len(expected)}"]
    for rel in to_push:
        if rel in pushed:
            lines.append(f"  push     {rel} sha256={expected[rel][:12]}…")
    for rel in already:
        lines.append(f"  skip     {rel} already verified on the NAS")
    for rel in need_hash:
        if rel in pushed and rel not in already:
            lines.append(f"  verify   {rel} sha256={expected[rel][:12]}… matches")
    lines.append(
        f"  summary: pushed={len(pushed)} skipped={len(already)} "
        f"verified={verified} errors=0"
    )
    _append_log(session, lines)

    return {
        "status": STATUS_VERIFIED,
        "pending": False,
        "ok": True,
        "dry_run": False,
        "pushed": pushed,
        "skipped": len(already),
        "verified": verified,
        "errors": [],
        "error": None,
        "nas": nas,
        "nas_relative": rel_path,
        "backed_up_at": now,
    }


def backup_raws(
    session: Session,
    *,
    cfg: UserConfig | None = None,
    root: str | Path | None = None,
    host: str | None = None,
    remote_root: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Push the session's RAW set to its canonical NAS tree and verify it.

    Dry-run capable and resumable per file.  Records provenance in
    ``session.yaml`` (``raw_backup``): local + NAS locations, ``backed_up_at``,
    and the ``verified`` flag.  An unreachable NAS leaves the backup marked
    pending; the import is not affected.
    """
    if session.source_mode == "referenced":
        return {
            "status": STATUS_SKIPPED,
            "pending": False,
            "ok": True,
            "dry_run": dry_run,
            "pushed": [],
            "skipped": 0,
            "verified": 0,
            "errors": [],
            "error": None,
            "reason": "referenced session: frames stay where they are (nothing was copied)",
        }
    cfg = cfg or load_config() or UserConfig()
    try:
        target = resolve_target(cfg, root=root, host=host, remote_root=remote_root)
    except BackupError as exc:
        return _record_pending(session, target=_fallback_target(cfg), error=str(exc), dry_run=dry_run)
    try:
        return _run_backup(session, target, cfg.nas_python, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 — a backup fault must never lose an import
        return _record_failure(
            session,
            target,
            f"{type(exc).__name__}: {exc}",
            pushed=[],
            skipped=0,
            verified=0,
            errors=[{"path": f"{RAW_DIR}/", "detail": str(exc)}],
        )


def _fallback_target(cfg: UserConfig) -> Target:
    """A target describing where the backup was meant to go, for pending records."""
    root = cfg.nas_archive_root or cfg.sync_remote_root
    return Target(host=cfg.nas_host or None, root=root)


def complete_pending_backup(
    session: Session, *, target: Target, python: str = "python3"
) -> dict[str, Any]:
    """Finish a pending (or failed) import backup from ``photo sync push``.

    Uses the same push and the same sha256 verification as the import hook.
    """
    return _run_backup(session, target, python, dry_run=False)


# ---------------------------------------------------------------------------
# Eviction gate
# ---------------------------------------------------------------------------


def eviction_block_reason(session: Session) -> str | None:
    """``None`` when local RAW copies may be evicted, else the reason they may not."""
    if session.source_mode == "referenced":
        return "referenced session: its frames are the originals in place"
    block = session.raw_backup or {}
    if block.get("status") != STATUS_VERIFIED or not block.get("verified"):
        status = block.get("status") or "no backup recorded"
        return f"no verified NAS backup (status: {status})"
    if not block.get("backed_up_at"):
        return "backup record has no backed_up_at timestamp"
    return None


def evict_local_raws(
    session: Session,
    *,
    cfg: UserConfig | None = None,
    root: str | Path | None = None,
    host: str | None = None,
    remote_root: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove local ``raw/`` copies, only after re-verifying the NAS copies.

    Refuses (``EvictionRefused``) unless the session carries a verified backup
    and every NAS copy still hashes to the recorded sha256.  Each removal is
    written to ``logs/eviction.log``.  The NAS copy is never touched.
    """
    reason = eviction_block_reason(session)
    if reason:
        raise EvictionRefused(f"refusing to evict local RAW copies: {reason}")

    raws = _local_raw_files(session)
    if not raws:
        return {
            "evicted": [],
            "files": 0,
            "bytes": 0,
            "dry_run": dry_run,
            "ok": True,
            "log": None,
        }

    cfg = cfg or load_config() or UserConfig()
    try:
        target = resolve_target(cfg, root=root, host=host, remote_root=remote_root)
    except BackupError as exc:
        raise EvictionRefused(
            f"refusing to evict local RAW copies: cannot reach the NAS ({exc})"
        ) from exc
    if not target.is_local:
        unreachable = _probe_host(str(target.host))
        if unreachable is not None:
            raise EvictionRefused(
                "refusing to evict local RAW copies: cannot confirm the NAS copy "
                f"(NAS unreachable: {unreachable})"
            )

    expected: dict[str, str] = {}
    missing: list[str] = []
    for raw in raws:
        sha = session.checksums.get(raw.name)
        if not sha:
            missing.append(raw.name)
        else:
            expected[f"{RAW_DIR}/{raw.name}"] = sha
    if missing:
        raise EvictionRefused(
            "refusing to evict local RAW copies: no sha256 in session.yaml for "
            + ", ".join(sorted(missing))
        )

    remote_dir = target.session_dir(session)
    try:
        got = hash_target(target, remote_dir, sorted(expected), python=cfg.nas_python)
    except SyncError as exc:
        raise EvictionRefused(
            f"refusing to evict local RAW copies: cannot check the NAS copy ({exc})"
        ) from exc

    problems: list[str] = []
    for rel, want in sorted(expected.items()):
        have = got.get(rel)
        if have is None:
            problems.append(f"{rel} is missing on the NAS")
        elif have != want:
            problems.append(f"{rel} on the NAS does not match the recorded checksum")
    if problems:
        raise EvictionRefused(
            "refusing to evict local RAW copies: " + "; ".join(problems)
        )

    sizes = {raw.name: raw.stat().st_size for raw in raws}
    total_bytes = sum(sizes.values())
    nas = target.display_path(f"{remote_dir}/{RAW_DIR}")
    if dry_run:
        return {
            "evicted": sorted(f"{RAW_DIR}/{name}" for name in sizes),
            "files": len(sizes),
            "bytes": total_bytes,
            "dry_run": True,
            "ok": True,
            "log": None,
        }

    now = _now_iso()
    log_lines = [f"[{now}] evict local raw copies after verified NAS backup (nas={nas})"]
    evicted: list[str] = []
    for raw in sorted(raws, key=lambda p: p.name):
        size = sizes[raw.name]
        try:
            raw.unlink()
        except FileNotFoundError:
            continue
        evicted.append(f"{RAW_DIR}/{raw.name}")
        log_lines.append(
            f"  evict    {RAW_DIR}/{raw.name} bytes={size} "
            f"sha256={expected[f'{RAW_DIR}/{raw.name}'][:12]}… nas={nas}/{raw.name}"
        )
    log_lines.append(
        f"  summary: evicted={len(evicted)} bytes={sum(sizes[name] for name in sizes if f'{RAW_DIR}/{name}' in evicted)} "
        f"nas_copy=kept"
    )
    _append_log(session, log_lines, name=EVICTION_LOG)

    entry = dict(session.raw_backup or {})
    entry["local_evicted"] = {
        "at": now,
        "files": len(evicted),
        "bytes": sum(sizes[name] for name in sizes if f"{RAW_DIR}/{name}" in evicted),
        "nas": nas,
    }
    session.raw_backup = entry
    session.counts["raw"] = len(session.list_raws())
    save_session(session)

    return {
        "evicted": evicted,
        "files": len(evicted),
        "bytes": entry["local_evicted"]["bytes"],
        "dry_run": False,
        "ok": True,
        "log": str(session.logs_dir() / EVICTION_LOG),
    }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def backup_locations(session: Session) -> dict[str, Any]:
    """Where the RAW set lives: local folder plus the canonical NAS location."""
    block = session.raw_backup or {}
    return {
        "local": str(session.raw_dir()),
        "nas": block.get("nas"),
        "nas_relative": block.get("nas_relative") or canonical_nas_rel(session),
        "host": block.get("host"),
        "root": block.get("root"),
        "verified": bool(block.get("verified")),
    }


def backup_state(session: Session) -> dict[str, Any]:
    """Small backup summary for ``photo status --json``."""
    block = session.raw_backup or {}
    status = str(block.get("status") or "none")
    return {
        "status": status,
        "verified": bool(block.get("verified")),
        "pending": status == STATUS_PENDING,
        "backed_up_at": block.get("backed_up_at"),
        "nas": block.get("nas"),
        "nas_relative": block.get("nas_relative"),
        "files": int(block.get("files") or 0),
        "verified_files": int(block.get("verified_files") or 0),
        "error": block.get("error"),
        "evicted": block.get("local_evicted"),
    }
