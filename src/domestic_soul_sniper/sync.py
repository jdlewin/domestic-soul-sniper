"""Per-session sync between this machine and the NAS over rsync/SSH (GSD-303).

One photo session moves between a laptop and the NAS with ``photo sync
<session>``.  No SMB mount: files go over SSH with rsync, one file at a time so
a run interrupted by sleep or a dropped link resumes at file granularity
(``rsync --partial`` keeps the partial file and skips finished ones).

What moves
----------
* Decision files (always, both directions): ``session.yaml``, ``tune.yaml``,
  ``tune.pp3``, ``selects/**``, ``rejects/**``.
* Finished work (push only): ``export/print/**`` and ``export/web/**`` JPEGs.
* RAWs (``raw/**``): only on request.  Push sends RAWs with ``--raws``.  Pull
  sends the RAWs the session's selects ask for; with no selects it sends none
  (``--raws`` pulls every RAW on the other side).

The manifest
------------
``session.yaml`` gains a ``sync`` block: host, remote path, last run, and a
per-file manifest ``{relative path: {size, sha256, local_mtime, remote_mtime,
synced_at}}``.  ``sha256`` is the content fingerprint both sides agreed on at
the last successful transfer (the *base*).  A file whose size and mtime still
match the recorded ones is not re-hashed, so a steady-state run costs a listing
and no disk reads; anything that changed is hashed and compared.

Safety
------
* Diverged copies are refused, never overwritten: local changed *and* remote
  changed since the base, and the two differ -> reported as a conflict.
* A delete never travels.  A file gone on one side is left alone (push never
  removes from the NAS, pull never removes locally).  Pull restores a file that
  went missing locally.
* Every transfer is re-hashed at the destination and compared to the expected
  fingerprint before the manifest records it.
* ``session.yaml`` travels without its ``path`` and ``sync`` keys: those are
  per-machine.  Pull merges the remote decision fields into the local session
  and keeps the local manifest.

Everything lands on the NAS under the one allowed write spot,
``<sync_remote_root>/<year>/<session-dir-name>/`` (default root
``/volume1/Photo Archive/domestic-soul-sniper/sessions``).  ``--root PATH``
points the whole command at a local folder instead of the NAS (tests, offline
rehearsal), the same trick ``photo catalog snapshot --root`` uses.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .config import UserConfig, load_config
from .session import SESSION_FILENAME, Session, save_session
from .snapshot import SnapshotError, _rsync, _sha256_file, _ssh_run

#: The NAS-side listing/hashing script, shipped in the repo and sent on stdin.
NAS_SYNC_PATH = Path(__file__).with_name("nas_sync.py")

DECISION_FILES = (SESSION_FILENAME, "tune.yaml", "tune.pp3")
DECISION_DIRS = ("selects", "rejects")
FINISHED_DIRS = ("export/print", "export/web")
RAW_DIRNAME = "raw"

#: Never synced: per-machine logs, drafts, and intermediates.
IGNORED_PREFIXES = ("logs/", "proof/", "graded/")
IGNORED_SUFFIXES = (".part", ".partial", ".tmp")

#: The keys of session.yaml that describe the work and can travel between
#: machines.  ``path`` and ``sync`` are deliberately absent: they are local.
TRAVELLING_SESSION_KEYS = (
    "name",
    "date",
    "camera",
    "stock",
    "color_stock",
    "source",
    "source_mode",
    "source_paths",
    "keywords",
    "gps",
    "strip_gps",
    "frame_gps",
    "frame_keywords",
    "time_shift",
    "original_first_dt",
    "corrected_first_dt",
    "dt_offset_seconds",
    "date_correction_source",
    "date_correction_confidence",
    "frame_corrections",
    "stages",
    "counts",
    "checksums",
    "raw_backup",
    "catalog_provenance",
    "created_at",
)

MTIME_EPSILON = 0.001
LOG_NAME = "sync.log"

#: Pull-side files up to this size get hashed on the far side to check the
#: transfer, even with no base to compare against.  Larger files (RAWs) lean on
#: rsync's own end-to-end checksum instead of burning the NAS CPU.
HASH_LIMIT = 8 * 1024 * 1024

PUSH = "push"
PULL = "pull"

#: Keep a half-finished file in place so a run interrupted by sleep or a
#: dropped link resumes where it stopped; finished files skip via the manifest.
#: Stock macOS rsync 2.6.9 supports --partial.
RSYNC_FLAGS = ("--partial",)


class SyncError(Exception):
    """The sync could not be planned or run (bad arguments, SSH/rsync failure)."""


@dataclass
class Target:
    """Where the other side lives: an SSH host, or a local stand-in folder."""

    host: str | None  # None -> local stand-in (``--root``)
    root: str

    @property
    def is_local(self) -> bool:
        return self.host is None

    def session_dir(self, session: Session) -> str:
        year = (session.date or "")[:4] or "unknown"
        return f"{self.root.rstrip('/')}/{year}/{session.root().name}"

    def display_path(self, remote_dir: str) -> str:
        if self.is_local:
            return remote_dir
        return f"{self.host}:{remote_dir}"


# ---------------------------------------------------------------------------
# session.yaml payload helpers
# ---------------------------------------------------------------------------


def travelling_payload(data: dict[str, Any]) -> dict[str, Any]:
    """The machine-independent part of a session dict, in a fixed key order."""
    return {key: data[key] for key in TRAVELLING_SESSION_KEYS if key in data}


def canonical_session_bytes(data: dict[str, Any]) -> bytes:
    """Serialise the travelling part of session.yaml (what crosses the wire)."""
    return yaml.safe_dump(
        travelling_payload(data), sort_keys=False, allow_unicode=True
    ).encode("utf-8")


def canonical_session_sha(data: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_session_bytes(data)).hexdigest()


def merge_session_data(local: Session, remote_text: str) -> dict[str, Any]:
    """Remote decision fields over the local session, keeping local path/sync."""
    remote = yaml.safe_load(remote_text) or {}
    if not isinstance(remote, dict):
        raise SyncError("remote session.yaml is not a mapping")
    merged = local.to_dict()
    merged.update(travelling_payload(remote))
    merged["path"] = local.path
    merged["sync"] = local.sync
    return merged


# ---------------------------------------------------------------------------
# Listing and hashing on either side
# ---------------------------------------------------------------------------


def _nas_script() -> str:
    return NAS_SYNC_PATH.read_text(encoding="utf-8")


def _ignored(rel: str) -> bool:
    if rel.startswith(IGNORED_PREFIXES):
        return True
    parts = rel.split("/")
    if any(part.startswith(".") for part in parts):
        return True
    return rel.endswith(IGNORED_SUFFIXES)


def _list_local(root: Path) -> dict[str, tuple[int, float]]:
    if not root.is_dir():
        return {}
    out: dict[str, tuple[int, float]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if _ignored(rel):
            continue
        stat = path.stat()
        out[rel] = (stat.st_size, round(stat.st_mtime, 3))
    return out


def list_target(
    target: Target, remote_dir: str, *, python: str = "python3"
) -> dict[str, tuple[int, float]]:
    """``{relative path: (size, mtime)}`` for the other side.  Missing dir = empty."""
    if target.is_local:
        return _list_local(Path(remote_dir))
    assert target.host is not None
    command = f"{shlex.quote(python)} - {shlex.quote(remote_dir)}"
    proc = _ssh_run(target.host, command, check=False, input_text=_nas_script())
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise SyncError(f"cannot list {target.host}:{remote_dir}: {reason}")
    out: dict[str, tuple[int, float]] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise SyncError(f"bad listing line from {target.host}: {line[:200]!r}") from exc
        rel = str(row.get("p") or "")
        if not rel or _ignored(rel):
            continue
        out[rel] = (int(row.get("s") or 0), round(float(row.get("m") or 0.0), 3))
    return out


#: Seconds one remote ``--hash`` request may take.  The old 300s SSH limit
#: cut a folder holding two 12 GB videos off at five minutes and dropped the
#: fingerprints the NAS had already computed.  Callers can raise it per run.
HASH_SSH_TIMEOUT = 1800


def hash_target(
    target: Target,
    remote_dir: str,
    rels: list[str],
    *,
    python: str = "python3",
    timeout: float = HASH_SSH_TIMEOUT,
) -> dict[str, str]:
    """sha256 for the given relative paths on the other side (one round trip)."""
    if not rels:
        return {}
    if target.is_local:
        base = Path(remote_dir)
        out: dict[str, str] = {}
        for rel in rels:
            path = base / rel
            if path.is_file():
                out[rel] = _sha256_file(path)
        return out
    assert target.host is not None
    quoted = " ".join(shlex.quote(rel) for rel in rels)
    command = f"{shlex.quote(python)} - {shlex.quote(remote_dir)} --hash {quoted}"
    proc = _ssh_run(
        target.host, command, check=False, input_text=_nas_script(), timeout=timeout
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise SyncError(f"cannot hash files on {target.host}: {reason}")
    out = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise SyncError(f"bad hash line from {target.host}: {line[:200]!r}") from exc
        rel = str(row.get("p") or "")
        if rel and row.get("sha256"):
            out[rel] = str(row["sha256"])
    return out


def _read_remote_session_yaml(target: Target, remote_dir: str) -> str | None:
    path = f"{remote_dir}/{SESSION_FILENAME}"
    if target.is_local:
        local = Path(path)
        return local.read_text(encoding="utf-8") if local.is_file() else None
    assert target.host is not None
    proc = _ssh_run(target.host, f"cat {shlex.quote(path)}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _ensure_dirs(target: Target, remote_dir: str, rel_dirs: set[str]) -> None:
    if not rel_dirs:
        return
    if target.is_local:
        for rel in sorted(rel_dirs):
            Path(remote_dir, rel).mkdir(parents=True, exist_ok=True)
        return
    assert target.host is not None
    paths = " ".join(shlex.quote(f"{remote_dir}/{rel}") for rel in sorted(rel_dirs))
    _ssh_run(target.host, f"mkdir -p {paths}")


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------


def _is_decision(rel: str) -> bool:
    if rel in DECISION_FILES:
        return True
    return any(rel.startswith(f"{name}/") for name in DECISION_DIRS)


def _is_finished(rel: str) -> bool:
    return any(rel.startswith(f"{name}/") for name in FINISHED_DIRS)


def _is_raw(rel: str) -> bool:
    if not rel.startswith(f"{RAW_DIRNAME}/"):
        return False
    return "/" not in rel[len(RAW_DIRNAME) + 1 :]


def _select_stems(paths: list[str]) -> set[str]:
    stems: set[str] = set()
    for rel in paths:
        if rel.startswith("selects/") and "/" not in rel[len("selects/") :]:
            stems.add(Path(rel).stem)
    return stems


def _raw_matches(stems: set[str], rel: str) -> bool:
    """Same matching rule as Session.target_raws: stem, DSCF part, suffix or substring."""
    name = Path(rel).stem
    orig = name.split("_")[-1] if "_" in name else name
    return any(s == name or s == orig or name.endswith(s) or s in name for s in stems)


def _same_mtime(left: Any, right: float) -> bool:
    try:
        return abs(float(left) - right) < MTIME_EPSILON
    except (TypeError, ValueError):
        return False


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _set_base(
    manifest: dict[str, dict[str, Any]],
    rel: str,
    sha: str,
    *,
    local_files: dict[str, tuple[int, float]],
    remote_files: dict[str, tuple[int, float]],
    now: str,
    direction: str | None,
) -> None:
    """Record the agreed content fingerprint for ``rel`` in the manifest."""
    size: int | None = None
    local_mtime: float | None = None
    remote_mtime: float | None = None
    if rel in local_files:
        size, local_mtime = local_files[rel]
    if rel in remote_files:
        remote_size, remote_mtime = remote_files[rel]
        if size is None:
            size = remote_size
    if direction == PUSH and local_mtime is not None:
        # rsync -a keeps timestamps, so the copy carries the source's mtime
        remote_mtime = local_mtime
    elif direction == PULL and remote_mtime is not None:
        local_mtime = remote_mtime
    manifest[rel] = {
        "size": size,
        "sha256": sha,
        "local_mtime": local_mtime,
        "remote_mtime": remote_mtime,
        "synced_at": now,
    }


def _backup_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Small shape of an import-time RAW backup result for sync output (GSD-311)."""
    return {
        "status": result.get("status"),
        "pending": result.get("status") == "pending",
        "ok": bool(result.get("ok")),
        "pushed": len(result.get("pushed") or []),
        "skipped": int(result.get("skipped") or 0),
        "verified": int(result.get("verified") or 0),
        "error": result.get("error"),
    }


def _append_log(session: Session, result: dict[str, Any]) -> None:
    lines = [f"[{_now_iso()}] sync {result['mode']} host={result['remote_path']}"]
    for act in result["actions"]:
        if act["action"] != "skip":
            lines.append(f"  {act['action']:8s} {act['path']} ({act['detail']})")
    for err in result["errors"]:
        lines.append(f"  error    {err['path']}: {err['detail']}")
    lines.append(
        f"  summary: pushed={len(result['pushed'])} pulled={len(result['pulled'])} "
        f"skipped={result['skipped']} conflicts={len(result['conflicts'])} "
        f"verified={result['verified']} errors={len(result['errors'])}"
    )
    logs_dir = session.logs_dir()
    logs_dir.mkdir(parents=True, exist_ok=True)
    log = logs_dir / LOG_NAME
    with log.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# The sync run
# ---------------------------------------------------------------------------


def sync_session(
    session: Session,
    *,
    mode: str = PUSH,
    dry_run: bool = False,
    raws: bool = False,
    host: str | None = None,
    remote_root: str | None = None,
    root: str | Path | None = None,
    cache: str | Path | None = None,
    cfg: UserConfig | None = None,
) -> dict[str, Any]:
    """Plan and run one sync of ``session``.  Returns a result dict."""
    if mode not in (PUSH, PULL):
        raise SyncError(f"unknown sync mode {mode!r} (use push or pull)")
    if session.source_mode == "referenced":
        raise SyncError(
            "referenced session: its frames are the originals on this machine, "
            "so there is nothing to sync; make a copied session to move it"
        )

    cfg = cfg or load_config() or UserConfig()
    if root is not None:
        target = Target(host=None, root=str(Path(root).expanduser().resolve()))
    else:
        resolved_host = host or cfg.nas_host
        if not resolved_host:
            raise SyncError("no NAS host configured (config nas_host or --host)")
        target = Target(host=resolved_host, root=remote_root or cfg.sync_remote_root)
    python = cfg.nas_python

    local_root = session.root()
    pull_root = Path(cache).expanduser().resolve() if cache else local_root
    remote_dir = target.session_dir(session)

    # GSD-311: an import-time RAW backup that could not reach the NAS left
    # itself marked pending (or failed).  A push finishes it here with the
    # same rsync + sha256 verification; a pending backup is never dropped.
    pending_backup = mode == PUSH and (session.raw_backup or {}).get("status") in (
        "pending",
        "failed",
    )
    backup_result: dict[str, Any] | None = None
    if pending_backup and not dry_run:
        from .backup import complete_pending_backup

        backup_result = complete_pending_backup(session, target=target, python=python)
    backup_summary: dict[str, Any] | None = None
    if backup_result is not None:
        backup_summary = _backup_summary(backup_result)
    elif pending_backup:
        backup_summary = {
            "status": (session.raw_backup or {}).get("status"),
            "pending": True,
            "dry_run": dry_run,
            "pushed": 0,
            "verified": 0,
            "error": (session.raw_backup or {}).get("error"),
        }

    manifest: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in ((session.sync or {}).get("manifest") or {}).items()
        if isinstance(v, dict)
    }

    local_files = _list_local(local_root)
    remote_files = list_target(target, remote_dir, python=python)

    # --- remote session.yaml: read it once when it is a decision candidate ---
    remote_session_text: str | None = None
    remote_session_sha: str | None = None
    if SESSION_FILENAME in remote_files:
        remote_session_text = _read_remote_session_yaml(target, remote_dir)
        if remote_session_text is None:
            remote_files.pop(SESSION_FILENAME, None)
        else:
            try:
                remote_session_sha = canonical_session_sha(
                    yaml.safe_load(remote_session_text) or {}
                )
            except yaml.YAMLError as exc:
                raise SyncError(f"remote {SESSION_FILENAME} is not valid YAML: {exc}") from exc

    local_session_sha = canonical_session_sha(session.to_dict())

    # --- candidate universe for this direction ---
    universe = set(local_files) | set(remote_files) | set(manifest)
    select_stems = _select_stems(sorted(set(local_files) | set(remote_files)))
    if mode == PUSH:
        universe = {
            rel
            for rel in universe
            if _is_decision(rel) or _is_finished(rel) or (raws and _is_raw(rel))
        }
    else:
        universe = {
            rel
            for rel in universe
            if _is_decision(rel)
            or (_is_raw(rel) and (raws or _raw_matches(select_stems, rel)))
        }

    # --- which files actually need hashing (skip the steady-state ones) ---
    local_cache: dict[str, str | None] = {}
    remote_cache: dict[str, str | None] = {}
    if SESSION_FILENAME in universe:
        if SESSION_FILENAME in local_files:
            local_cache[SESSION_FILENAME] = local_session_sha
        if remote_session_sha is not None:
            remote_cache[SESSION_FILENAME] = remote_session_sha

    local_need: list[str] = []
    remote_need: list[str] = []
    for rel in sorted(universe):
        entry = manifest.get(rel) or {}
        if rel in local_files and rel not in local_cache:
            size, mtime = local_files[rel]
            unchanged = (
                entry.get("sha256")
                and entry.get("size") == size
                and _same_mtime(entry.get("local_mtime"), mtime)
            )
            if unchanged:
                # Size and mtime still match what we last synced: no re-read.
                local_cache[rel] = str(entry["sha256"])
            else:
                local_need.append(rel)
        if rel in remote_files and rel not in remote_cache:
            size, mtime = remote_files[rel]
            unchanged = (
                entry.get("sha256")
                and entry.get("size") == size
                and _same_mtime(entry.get("remote_mtime"), mtime)
            )
            if unchanged:
                remote_cache[rel] = str(entry["sha256"])
            # Only hash a remote file when its fingerprint can change a decision:
            # it has a base to compare against, or a local twin to compare with.
            elif entry or rel in local_files:
                remote_need.append(rel)
    for rel in local_need:
        local_cache[rel] = _sha256_file(local_root / rel)
    remote_cache.update(hash_target(target, remote_dir, remote_need, python=python))

    def local_sha(rel: str) -> str | None:
        return local_cache.get(rel) if rel in local_files else None

    def remote_sha(rel: str) -> str | None:
        return remote_cache.get(rel) if rel in remote_files else None

    # --- classify every candidate ---
    actions: list[dict[str, Any]] = []
    to_push: list[str] = []
    to_pull: list[str] = []
    conflicts: list[str] = []
    refreshed: list[tuple[str, str]] = []

    for rel in sorted(universe):
        entry = manifest.get(rel)
        base = (entry or {}).get("sha256")
        l_here = rel in local_files
        r_here = rel in remote_files
        l_sha = local_sha(rel)
        r_sha = remote_sha(rel)

        def record(action: str, detail: str, _rel: str = rel) -> None:
            actions.append({"path": _rel, "action": action, "detail": detail})

        if not l_here and not r_here:
            record("skip", "gone from both sides; dropping the manifest entry")
            manifest.pop(rel, None)
            continue

        if entry is None:
            if l_here and r_here:
                if l_sha is not None and l_sha == r_sha:
                    record("skip", "identical on both sides; recording the base")
                    refreshed.append((rel, str(l_sha)))
                else:
                    conflicts.append(rel)
                    record("conflict", "differs on both sides and has no sync record")
            elif l_here:
                if mode == PUSH:
                    to_push.append(rel)
                    record("push", "new here, not on the other side yet")
                else:
                    record("skip", "only here; nothing to pull")
            else:
                if mode == PULL:
                    to_pull.append(rel)
                    record("pull", "new on the other side")
                else:
                    record("skip", "only on the other side")
            continue

        if l_here and r_here:
            if l_sha is not None and l_sha == r_sha:
                record("skip", "verified identical")
                refreshed.append((rel, str(l_sha)))
            elif l_sha != base and r_sha != base:
                conflicts.append(rel)
                record("conflict", "changed on both sides since the last sync")
            elif l_sha != base:
                if mode == PUSH:
                    to_push.append(rel)
                    record("push", "changed here, untouched there")
                else:
                    record("skip", "changed here; run --push to send it")
            else:
                if mode == PULL:
                    to_pull.append(rel)
                    record("pull", "changed there, untouched here")
                else:
                    record("skip", "changed there; run --pull to fetch it")
            continue

        if l_here and not r_here:
            if mode == PUSH:
                to_push.append(rel)
                record("push", "missing on the other side (deletes never travel)")
            else:
                record("skip", "missing on the other side; deletes never travel")
            continue

        # remote only
        if mode == PULL:
            to_pull.append(rel)
            record("pull", "missing here (restoring from the other side)")
        else:
            record("skip", "missing here; deletes never travel")

    # session.yaml goes last so an interrupted run leaves the other side's
    # decision file describing what actually arrived.
    to_push.sort(key=lambda rel: (rel == SESSION_FILENAME, rel))
    to_pull.sort(key=lambda rel: (rel == SESSION_FILENAME, rel))

    # A pull into a machine that has never seen the session has no base to
    # check against; hash the small files on the far side so the copy is still
    # verified end to end.
    if mode == PULL:
        extra_hash = [
            rel
            for rel in to_pull
            if rel != SESSION_FILENAME
            and remote_sha(rel) is None
            and remote_files.get(rel, (0, 0.0))[0] <= HASH_LIMIT
        ]
        if extra_hash:
            remote_cache.update(hash_target(target, remote_dir, extra_hash, python=python))

    had_session_yaml = (local_root / SESSION_FILENAME).is_file()

    result: dict[str, Any] = {
        "session": session.name,
        "session_path": str(local_root),
        "mode": mode,
        "dry_run": dry_run,
        "raws": raws,
        "host": target.host,
        "remote_path": target.display_path(remote_dir),
        "local_path": str(local_root),
        "pull_root": str(pull_root),
        "actions": actions,
        "pushed": [],
        "pulled": [],
        "skipped": sum(1 for a in actions if a["action"] == "skip"),
        "conflicts": conflicts,
        "errors": [],
        "verified": 0,
        "ok": not conflicts,
        "raw_backup": backup_summary,
    }
    if dry_run:
        result["pushed"] = list(to_push)
        result["pulled"] = list(to_pull)
        return result

    # A conflict stops the whole run before anything moves: nothing is
    # overwritten, nothing is half-applied, nothing is silently resolved.
    if conflicts:
        result["errors"] = []
        result["ok"] = False
        _append_log(session, result)
        return result

    now = _now_iso()
    pushed: list[str] = []
    pulled: list[str] = []
    errors: list[dict[str, str]] = []
    verified = 0
    if backup_result is not None and backup_result.get("status") == "failed":
        errors.append(
            {
                "path": "raw/",
                "detail": str(backup_result.get("error") or "raw backup failed"),
            }
        )

    # ---------- push ----------
    if to_push:
        push_dirs = {str(Path(rel).parent) for rel in to_push if "/" in rel}
        _ensure_dirs(target, remote_dir, push_dirs)
    with tempfile.TemporaryDirectory() as tmpdir:
        for rel in to_push:
            if rel == SESSION_FILENAME:
                staged = Path(tmpdir) / "session.yaml"
                staged.write_bytes(canonical_session_bytes(session.to_dict()))
                local_path = staged
                expected = local_session_sha
            else:
                local_path = local_root / rel
                expected = local_sha(rel) or _sha256_file(local_path)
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
            local_cache[rel] = expected

    if pushed:
        actual = hash_target(target, remote_dir, pushed, python=python)
        for rel in pushed:
            expected = local_cache.get(rel)
            got = actual.get(rel)
            if got is None or (expected is not None and got != expected):
                errors.append(
                    {
                        "path": rel,
                        "detail": (
                            f"checksum mismatch after push: expected {expected}, got {got}"
                        ),
                    }
                )
                continue
            verified += 1
            _set_base(
                manifest,
                rel,
                got,
                local_files=local_files,
                remote_files=remote_files,
                now=now,
                direction=PUSH,
            )

    # ---------- pull ----------
    if to_pull:
        for rel_dir in sorted({str(Path(rel).parent) for rel in to_pull if "/" in rel}):
            (pull_root / rel_dir).mkdir(parents=True, exist_ok=True)
        for rel in to_pull:
            if rel == SESSION_FILENAME:
                if remote_session_text is None:
                    errors.append(
                        {"path": rel, "detail": "remote session.yaml could not be read"}
                    )
                    continue
                try:
                    merged = merge_session_data(session, remote_session_text)
                    session = Session.from_dict(merged)
                except (SyncError, KeyError, yaml.YAMLError) as exc:
                    errors.append(
                        {"path": rel, "detail": f"cannot merge session.yaml: {exc}"}
                    )
                    continue
                save_session(session)
                if pull_root != local_root:
                    (pull_root / SESSION_FILENAME).write_bytes(
                        canonical_session_bytes(session.to_dict())
                    )
                pulled.append(rel)
                sha = remote_session_sha or canonical_session_sha(session.to_dict())
                if remote_session_sha is not None:
                    verified += 1
                _set_base(
                    manifest,
                    rel,
                    sha,
                    local_files=local_files,
                    remote_files=remote_files,
                    now=now,
                    direction=PULL,
                )
                continue
            dest = pull_root / rel
            expected = remote_sha(rel)
            try:
                if target.is_local:
                    _rsync(f"{remote_dir}/{rel}", str(dest), extra=RSYNC_FLAGS)
                else:
                    _rsync(f"{target.host}:{remote_dir}/{rel}", str(dest), extra=RSYNC_FLAGS)
            except SnapshotError as exc:
                errors.append({"path": rel, "detail": f"rsync failed: {exc}"})
                continue
            got = _sha256_file(dest) if dest.is_file() else None
            if got is None or (expected is not None and got != expected):
                errors.append(
                    {
                        "path": rel,
                        "detail": (
                            f"checksum mismatch after pull: expected {expected}, got {got}"
                        ),
                    }
                )
                continue
            pulled.append(rel)
            verified += 1
            local_cache[rel] = got
            _set_base(
                manifest,
                rel,
                got,
                local_files=local_files,
                remote_files=remote_files,
                now=now,
                direction=PULL,
            )

    # ---------- refresh bases for files already identical ----------
    for rel, sha in refreshed:
        if rel in pushed or rel in pulled or rel in conflicts:
            continue
        _set_base(
            manifest,
            rel,
            sha,
            local_files=local_files,
            remote_files=remote_files,
            now=now,
            direction=None,
        )

    result.update(
        {
            "pushed": pushed,
            "pulled": pulled,
            "errors": errors,
            "verified": verified,
            "ok": not conflicts and not errors,
        }
    )
    if not (had_session_yaml or pushed or pulled or errors):
        # Nothing on the other side and nothing here yet: leave the folder alone
        # instead of inventing a session.yaml.
        return result
    session.sync = {
        "host": target.host,
        "remote_root": target.root,
        "remote_path": remote_dir,
        "last_sync": now,
        "last_direction": mode,
        "last_result": {
            "pushed": len(pushed),
            "pulled": len(pulled),
            "skipped": result["skipped"],
            "conflicts": conflicts,
            "errors": [e["path"] for e in errors],
            "verified": verified,
        },
        "manifest": manifest,
    }
    save_session(session)
    _append_log(session, result)
    return result


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def local_session_for(path: str | Path) -> Session:
    """A bare Session for a local folder that has no session.yaml yet.

    Used by ``photo sync <dir> --pull`` on a machine that has never seen the
    session: the folder name carries the date and slug, and the pulled
    session.yaml fills in the rest.
    """
    root = Path(path).expanduser().resolve()
    date = "unknown"
    head = root.name[:10]
    if len(head) == 10 and head[4] == "-" and head[7] == "-" and head.replace("-", "").isdigit():
        date = head
    return Session(name=root.name, date=date, path=str(root))


def format_sync_human(result: dict[str, Any]) -> str:
    verb = "would move" if result.get("dry_run") else "moved"
    lines = [
        f"session: {result['session']} ({result['mode']}{' dry-run' if result.get('dry_run') else ''})",
        f"local:   {result['local_path']}",
        f"remote:  {result['remote_path']}",
    ]
    for act in result["actions"]:
        if act["action"] == "skip":
            continue
        lines.append(f"  {act['action']:8s} {act['path']} — {act['detail']}")
    for err in result.get("errors") or []:
        lines.append(f"  error    {err['path']} — {err['detail']}")
    lines.append(
        f"{verb}: pushed={len(result['pushed'])} pulled={len(result['pulled'])} "
        f"skipped={result['skipped']} conflicts={len(result['conflicts'])} "
        f"verified={result['verified']} errors={len(result.get('errors') or [])}"
    )
    if result["conflicts"]:
        lines.append(
            "conflicts (left untouched, both sides changed since the last sync): "
            + ", ".join(result["conflicts"])
        )
    backup = result.get("raw_backup")
    if backup:
        text = f"raw backup: {backup.get('status')} (pushed={backup.get('pushed', 0)}"
        if backup.get("verified"):
            text += f" verified={backup['verified']}"
        text += ")"
        if backup.get("error"):
            text += f" — {backup['error']}"
        lines.append(text)
    if result.get("dry_run"):
        lines.append("dry run: nothing was written")
    return "\n".join(lines)


def sync_state(session: Session) -> dict[str, Any]:
    """Small sync summary for ``photo status --json``."""
    block = session.sync or {}
    manifest = block.get("manifest") or {}
    return {
        "configured": bool(block),
        "host": block.get("host"),
        "remote_path": block.get("remote_path"),
        "last_sync": block.get("last_sync"),
        "last_direction": block.get("last_direction"),
        "tracked_files": len(manifest) if isinstance(manifest, dict) else 0,
        "last_result": block.get("last_result"),
    }
