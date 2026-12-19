"""Preview and permanently remove rejected images from a session.

Two separate jobs (GSD-306):

1. Local cache eviction (``backup.evict_local_raws``) removes local ``raw/``
   copies after a verified NAS backup.  It never touches the NAS copy.
2. Rejected-master purge (``purge_rejected_masters``) deletes rejected frames
   (RAW + proof + graded + exported variants) only after a cooling-off period
   has passed since the rejection and every kept frame has an export.  It is
   explicit, confirmed, dry-run first, and writes a manifest with path, sha256,
   bytes freed and timestamp.  The NAS copy is never deleted here: the manifest
   lists the NAS targets for a deliberate deletion sync.

A rejected frame is removed everywhere: its RAW, its proof, and every graded
and exported variant (mono + color in a dual-variant session).
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import UserConfig, load_config
from .paths import DEFAULT_KEPT_RAW_REMOTE_ROOT
from .session import Session, frame_stem, list_jpegs, save_session


def _base_stem(path: Path | str) -> str:
    return frame_stem(path)


def _matches_reject(session: Session, path: Path, rejected: set[str]) -> bool:
    stem = _base_stem(path)
    orig = stem.split("_")[-1] if "_" in stem else stem
    return session._is_rejected(stem, orig, rejected)


def _rejected_files(session: Session) -> dict[str, list[Path]]:
    rejected = session.reject_stems()
    groups = {
        "raw": [],
        "proofs": [],
        "graded": [],
        "print": [],
        "web": [],
    }
    if not rejected:
        return groups

    # Referenced sessions point at the originals in place: those frames are
    # never candidates for deletion, so the preview does not list them.
    if session.source_mode != "referenced" and session.raw_dir().is_dir():
        groups["raw"] = [
            p for p in session.list_raws() if _matches_reject(session, p, rejected)
        ]
    directories = {
        "proofs": [session.proof_neutral_dir()],
        "graded": list(session.variant_dirs("graded").values()),
        "print": list(session.variant_dirs("print").values()),
        "web": list(session.variant_dirs("web").values()),
    }
    for kind, folders in directories.items():
        hits: list[Path] = []
        for directory in folders:
            if not directory.is_dir():
                continue
            hits.extend(
                p
                for p in sorted(directory.iterdir())
                if p.is_file()
                and p.suffix.lower() in (".jpg", ".jpeg")
                and _matches_reject(session, p, rejected)
            )
        groups[kind] = hits
    return groups


def _variant_breakdown(session: Session, groups: dict[str, list[Path]]) -> dict[str, int]:
    """Rejected file counts per variant folder (dual-variant sessions only)."""
    out: dict[str, int] = {}
    for kind in ("graded", "print", "web"):
        for variant, directory in session.variant_dirs(kind).items():
            out[f"{kind}_{variant}"] = sum(
                1 for p in groups[kind] if p.parent == directory
            )
    return out


def rejected_manifest(session: Session) -> dict:
    """Return counts and sizes without deleting anything."""
    groups = _rejected_files(session)
    files = [p for paths in groups.values() for p in paths]
    counts = {kind: len(paths) for kind, paths in groups.items()}
    out = {
        "images": len({_base_stem(p) for p in files}),
        "files": len(files),
        "bytes": sum(p.stat().st_size for p in files if p.is_file()),
        **counts,
        "derivatives": sum(counts[k] for k in ("proofs", "graded", "print", "web")),
    }
    if session.dual_variant():
        out.update(_variant_breakdown(session, groups))
    if session.source_mode == "referenced":
        rejected = session.reject_stems()
        out["originals_protected"] = sum(
            1 for p in session.list_raws() if _matches_reject(session, p, rejected)
        )
    return out


def delete_rejected(session: Session, *, expected_files: int | None = None) -> dict:
    """Delete rejected RAFs and derived JPEGs, never the import source.

    Reject markers and other session metadata are retained. ``expected_files``
    lets the UI refuse to proceed if the manifest changed after confirmation.
    """
    if session.source_mode == "referenced":
        raise RuntimeError(
            "refusing to delete files for a referenced session: its frames are "
            "the originals in place and are never modified or deleted"
        )
    groups = _rejected_files(session)
    expected = sum(len(paths) for paths in groups.values())
    if expected_files is not None and expected_files != expected:
        raise RuntimeError(
            f"rejected files changed ({expected_files} reviewed, {expected} now); review again"
        )

    deleted: list[tuple[Path, int]] = []
    errors: list[str] = []
    for paths in groups.values():
        for path in paths:
            try:
                size = path.stat().st_size
                path.unlink()
                deleted.append((path, size))
            except FileNotFoundError:
                continue
            except OSError as e:
                errors.append(f"{path}: {e}")

    deleted_raw_names = {p.name for p, _ in deleted if p.parent == session.raw_dir()}
    session.checksums = {
        name: digest
        for name, digest in session.checksums.items()
        if name not in deleted_raw_names
    }
    live = session.output_counts()
    session.counts.update(
        {
            "raw": len(session.list_raws()),
            "proof_neutral": len(list_jpegs(session.proof_neutral_dir())),
            "graded": live["graded"],
            "export_print": live["export_print"],
            "export_web": live["export_web"],
        }
    )
    if session.dual_variant():
        for key in (
            "graded_mono",
            "graded_color",
            "export_print_mono",
            "export_print_color",
            "export_web_mono",
            "export_web_color",
        ):
            session.counts[key] = live[key]
    session.stages.proofed = bool(session.counts["proof_neutral"])
    session.stages.graded = bool(session.counts["graded"])
    session.stages.exported = bool(
        session.counts["export_print"] or session.counts["export_web"]
    )
    save_session(session)

    session.logs_dir().mkdir(parents=True, exist_ok=True)
    log_path = session.logs_dir() / f"delete-rejected-{int(time.time())}.log"
    lines = [f"DELETED {p.relative_to(session.root())} bytes={size}" for p, size in deleted]
    lines.extend(f"ERROR {error}" for error in errors)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "files": len(deleted),
        "bytes": sum(size for _, size in deleted),
        "raw": sum(1 for p, _ in deleted if p.parent == session.raw_dir()),
        "derivatives": sum(1 for p, _ in deleted if p.parent != session.raw_dir()),
        "errors": errors,
        "log": str(log_path),
    }


# ---------------------------------------------------------------------------
# GSD-306: cooling-off period, hygiene report, and rejected-master purge
# ---------------------------------------------------------------------------

#: Default days a reject stays recoverable.  A human sets the real number in
#: config (``cooling_off_days``) or per shoot (``session.cooling_off_days``).
DEFAULT_COOLING_OFF_DAYS = 30
#: The word a real purge run must carry, after the dry run was reviewed.
PURGE_CONFIRM = "PURGE"
PURGE_MANIFEST_PREFIX = "purge-manifest-"
PURGE_LOG = "purge.log"


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def _now_ts(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _match_frame(stem: str, mark: str) -> bool:
    orig = stem.split("_")[-1] if "_" in stem else stem
    return mark == stem or mark == orig or stem.endswith(mark)


def cooling_off_setting(session: Session, cfg: UserConfig | None = None) -> tuple[int, str]:
    """Days before a reject is purge-eligible, and where the number came from."""
    if session.cooling_off_days is not None:
        return max(0, int(session.cooling_off_days)), "session"
    if cfg is not None:
        return max(0, int(cfg.cooling_off_days)), "config"
    return DEFAULT_COOLING_OFF_DAYS, "default"


def reject_markers(session: Session) -> dict[str, Path]:
    """Reject marker files: marker stem -> path."""
    rej = session.rejects_dir()
    out: dict[str, Path] = {}
    if not rej.is_dir():
        return out
    for p in sorted(rej.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_file() or p.is_symlink():
            out[Path(p.name).stem] = p
    return out


def rejection_times(session: Session) -> dict[str, float | None]:
    """Marker stem -> reject time (the marker file's mtime), None if missing.

    Reject markers carry no timestamp of their own, so the marker file's
    modification time is the reject time.  A marker whose time cannot be read
    (or is zero) has no usable time and blocks the purge for that frame.
    """
    out: dict[str, float | None] = {}
    for stem, path in reject_markers(session).items():
        try:
            stamp = float(path.stat().st_mtime)
        except OSError:
            out[stem] = None
            continue
        out[stem] = stamp if stamp > 0 else None
    return out


def _frame_stems(session: Session) -> list[str]:
    """Every frame this session still knows about: local RAWs plus proofs.

    Proofs stay behind after a local cache eviction, so they keep the frame
    list intact when ``raw/`` is already gone.
    """
    stems: list[str] = []
    seen: set[str] = set()
    for raw in session.list_raws():
        stem = _base_stem(raw)
        if stem not in seen:
            seen.add(stem)
            stems.append(stem)
    for proof in list_jpegs(session.proof_neutral_dir()):
        stem = _base_stem(proof)
        if stem not in seen:
            seen.add(stem)
            stems.append(stem)
    return sorted(stems)


def _local_raws_by_stem(session: Session) -> dict[str, Path]:
    return {_base_stem(raw): raw for raw in session.list_raws()}


def _classify_frames(session: Session) -> tuple[list[str], list[str], list[str]]:
    """Split the session's frames into kept, rejected, and undecided stems."""
    rejected_marks = session.reject_stems()
    selected_marks = set(session.select_stems() or [])
    kept: list[str] = []
    rejected: list[str] = []
    undecided: list[str] = []
    for stem in _frame_stems(session):
        orig = stem.split("_")[-1] if "_" in stem else stem
        if session._is_rejected(stem, orig, rejected_marks):
            rejected.append(stem)
        elif selected_marks and any(_match_frame(stem, m) for m in selected_marks):
            kept.append(stem)
        else:
            undecided.append(stem)
    return kept, rejected, undecided


def keeper_export_gaps(session: Session, keepers: list[str] | None = None) -> list[str]:
    """Session-relative export paths still missing for the kept frames."""
    if keepers is None:
        keepers = _classify_frames(session)[0]
    gaps: list[str] = []
    for stem in keepers:
        for kind, suffix in (("print", "_print"), ("web", "_web")):
            for directory in session.variant_dirs(kind).values():
                expected = directory / f"{stem}{suffix}.jpg"
                if not expected.is_file():
                    gaps.append(str(expected.relative_to(session.root())))
    return gaps


def _rejected_by_stem(session: Session) -> dict[str, list[tuple[str, Path]]]:
    """Rejected frame stem -> [(kind, path)] for every file delete_rejected covers."""
    groups = _rejected_files(session)
    out: dict[str, list[tuple[str, Path]]] = {}
    for kind, paths in groups.items():
        for path in paths:
            out.setdefault(_base_stem(path), []).append((kind, path))
    return out


def kept_raw_placement(session: Session, cfg: UserConfig | None = None) -> dict[str, str]:
    """Where kept RAWs belong: their own tree outside the Plex folders (GSD-304)."""
    root = ((cfg.kept_raw_root if cfg is not None else "") or DEFAULT_KEPT_RAW_REMOTE_ROOT)
    root = root.rstrip("/")
    year = (session.date or "")[:4] or "unknown"
    relative = f"{year}/{session.root().name}"
    return {
        "root": root,
        "relative": relative,
        "path": f"{root}/{relative}",
        "note": "outside the Plex photo folders (GSD-304)",
    }


def _analyse(
    session: Session, cfg: UserConfig | None, now_ts: float
) -> dict[str, Any]:
    """Shared gating for the hygiene report and the purge plan."""
    days, source = cooling_off_setting(session, cfg)
    kept, rejected, undecided = _classify_frames(session)
    blocked: list[str] = []
    if session.source_mode == "referenced":
        blocked.append(
            "referenced session: its frames are the originals in place and are never deleted"
        )
    gaps = keeper_export_gaps(session, kept)
    if gaps:
        blocked.append(f"keepers not exported: {len(gaps)} export file(s) missing")

    times_by_marker = rejection_times(session)
    by_stem = _rejected_by_stem(session)
    rejected_stems = sorted({_base_stem(p) for p in rejected})
    eligible: list[str] = []
    waiting: list[dict[str, Any]] = []
    for stem in rejected_stems:
        matched = [m for m in times_by_marker if _match_frame(stem, m)]
        stamps: list[float] = []
        missing_time = not matched
        for marker in matched:
            value = times_by_marker[marker]
            if value is None:
                missing_time = True
            else:
                stamps.append(float(value))
        if missing_time or not stamps:
            waiting.append(
                {
                    "stem": stem,
                    "rejected_at": None,
                    "eligible_at": None,
                    "reason": "missing reject time",
                }
            )
            continue
        rejected_at = max(stamps)  # latest re-reject restarts the clock
        eligible_at = rejected_at + days * 86400
        if now_ts < eligible_at:
            waiting.append(
                {
                    "stem": stem,
                    "rejected_at": _iso(rejected_at),
                    "eligible_at": _iso(eligible_at),
                    "reason": "cooling-off",
                }
            )
            continue
        if blocked:
            waiting.append(
                {
                    "stem": stem,
                    "rejected_at": _iso(rejected_at),
                    "eligible_at": _iso(eligible_at),
                    "reason": "session blocked",
                }
            )
            continue
        eligible.append(stem)

    return {
        "cooling_off_days": days,
        "cooling_off_source": source,
        "keep": kept,
        "rejected": rejected,
        "undecided": undecided,
        "missing_exports": gaps,
        "blocked": blocked,
        "by_stem": by_stem,
        "eligible": eligible,
        "waiting": waiting,
    }


def _bytes_of(paths: list[Path]) -> int:
    return sum(p.stat().st_size for p in paths if p.is_file())


def hygiene(session: Session, *, cfg: UserConfig | None = None, now: float | None = None) -> dict[str, Any]:
    """Per-session hygiene block: undecided, purge-eligible, kept RAW counts/bytes."""
    cfg = cfg if cfg is not None else (load_config() or UserConfig())
    a = _analyse(session, cfg, _now_ts(now))
    by_stem: dict[str, list[tuple[str, Path]]] = a["by_stem"]
    raws = _local_raws_by_stem(session)
    eligible_files = [
        (kind, path) for stem in a["eligible"] for kind, path in by_stem.get(stem, [])
    ]
    waiting_files = [
        (kind, path)
        for stem, files in by_stem.items()
        if stem not in set(a["eligible"])
        for kind, path in files
    ]
    return {
        "cooling_off_days": a["cooling_off_days"],
        "cooling_off_source": a["cooling_off_source"],
        "frames": {
            "total": len(a["keep"]) + len(a["rejected"]) + len(a["undecided"]),
            "kept": len(a["keep"]),
            "rejected": len(a["rejected"]),
            "undecided": len(a["undecided"]),
        },
        "undecided": {
            "count": len(a["undecided"]),
            "bytes": _bytes_of([raws[s] for s in a["undecided"] if s in raws]),
        },
        "purge_eligible": {
            "count": len(a["eligible"]),
            "bytes": _bytes_of([path for _, path in eligible_files]),
            "images": sorted(a["eligible"]),
        },
        "rejects_waiting": {
            "count": len(a["rejected"]) - len(a["eligible"]),
            "bytes": _bytes_of([path for _, path in waiting_files]),
            "items": a["waiting"],
        },
        "kept_raws": {
            "count": len(a["keep"]),
            "bytes": _bytes_of([raws[s] for s in a["keep"] if s in raws]),
        },
        "keepers_exported": not a["missing_exports"],
        "missing_exports": a["missing_exports"],
        "blocked": a["blocked"],
        "kept_raw_placement": kept_raw_placement(session, cfg),
    }


def _nas_targets(session: Session, stems: list[str]) -> tuple[list[str], str]:
    """NAS paths a deliberate deletion sync must remove for these rejected stems."""
    block = session.raw_backup or {}
    if not block.get("verified") or not block.get("nas"):
        return [], "no verified NAS backup recorded: nothing to propagate"
    nas_dir = str(block["nas"]).rstrip("/")
    wanted = set(stems)
    names: set[str] = {
        raw.name for raw in session.list_raws() if _base_stem(raw) in wanted
    }
    # After a local eviction the local RAW is gone; the checksum keys still name it.
    names.update(
        name for name in session.checksums if _base_stem(Path(name)) in wanted
    )
    return [f"{nas_dir}/{name}" for name in sorted(names)], (
        "delete on the NAS only through a deliberate deletion sync; purge never touches it"
    )


def purge_plan(session: Session, *, cfg: UserConfig | None = None, now: float | None = None) -> dict[str, Any]:
    """Dry run: every file a real purge would delete, with sha256, bytes and time."""
    cfg = cfg if cfg is not None else (load_config() or UserConfig())
    now_ts = _now_ts(now)
    a = _analyse(session, cfg, now_ts)
    by_stem: dict[str, list[tuple[str, Path]]] = a["by_stem"]
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    for stem in a["eligible"]:
        for kind, path in sorted(by_stem.get(stem, []), key=lambda item: str(item[1])):
            if not path.is_file():
                continue
            digest = _sha256_file(path)
            recorded = session.checksums.get(path.name)
            if kind == "raw" and recorded and recorded != digest:
                problems.append(
                    f"{path.relative_to(session.root())}: sha256 changed since import"
                )
            entries.append(
                {
                    "path": str(path),
                    "relative": str(path.relative_to(session.root())),
                    "kind": kind,
                    "stem": stem,
                    "bytes": path.stat().st_size,
                    "sha256": digest,
                }
            )
    entries.sort(key=lambda e: e["relative"])
    nas_targets, nas_note = _nas_targets(session, a["eligible"])
    return {
        "dry_run": True,
        "now": _iso(now_ts),
        "cooling_off_days": a["cooling_off_days"],
        "cooling_off_source": a["cooling_off_source"],
        "frames": {
            "total": len(a["keep"]) + len(a["rejected"]) + len(a["undecided"]),
            "kept": len(a["keep"]),
            "rejected": len(a["rejected"]),
            "undecided": len(a["undecided"]),
        },
        "keepers_exported": not a["missing_exports"],
        "missing_exports": a["missing_exports"],
        "blocked": a["blocked"],
        "problems": problems,
        "eligible_images": sorted(a["eligible"]),
        "waiting": a["waiting"],
        "entries": entries,
        "files": len(entries),
        "images": len(a["eligible"]),
        "bytes": sum(e["bytes"] for e in entries),
        "nas": {
            "performed": False,
            "note": nas_note,
            "targets": nas_targets,
        },
    }


def _refresh_after_purge(session: Session, deleted_raw_names: set[str]) -> None:
    session.checksums = {
        name: digest
        for name, digest in session.checksums.items()
        if name not in deleted_raw_names
    }
    live = session.output_counts()
    session.counts.update(
        {
            "raw": len(session.list_raws()),
            "proof_neutral": len(list_jpegs(session.proof_neutral_dir())),
            "graded": live["graded"],
            "export_print": live["export_print"],
            "export_web": live["export_web"],
        }
    )
    if session.dual_variant():
        for key in (
            "graded_mono",
            "graded_color",
            "export_print_mono",
            "export_print_color",
            "export_web_mono",
            "export_web_color",
        ):
            session.counts[key] = live[key]
    session.stages.proofed = bool(session.counts["proof_neutral"])
    session.stages.graded = bool(session.counts["graded"])
    session.stages.exported = bool(
        session.counts["export_print"] or session.counts["export_web"]
    )
    save_session(session)


def purge_rejected_masters(
    session: Session,
    *,
    cfg: UserConfig | None = None,
    confirm: str | None = None,
    expected_files: int | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Delete rejected masters (RAW + derivatives) after the cooling-off period.

    Dry run returns the plan and changes nothing.  A real run needs
    ``confirm="PURGE"`` and, when given, an ``expected_files`` count that still
    matches the plan.  Every deleted file is recorded in a manifest under
    ``logs/`` with path, sha256, bytes freed, and timestamp.  The NAS copy is
    never deleted here; the manifest lists the NAS targets for a deliberate
    deletion sync.  Reject markers stay in place as the decision record.
    """
    now_ts = _now_ts(now)
    plan = purge_plan(session, cfg=cfg, now=now_ts)
    if dry_run:
        return plan
    if session.source_mode == "referenced":
        raise RuntimeError(
            "refusing to purge a referenced session: its frames are the "
            "originals in place and are never modified or deleted"
        )
    if plan["blocked"]:
        raise RuntimeError("refusing to purge: " + "; ".join(plan["blocked"]))
    if plan["problems"]:
        raise RuntimeError("refusing to purge: " + "; ".join(plan["problems"]))
    if confirm != PURGE_CONFIRM:
        raise RuntimeError(
            f"refusing to purge rejected masters: confirmation required "
            f"(review the dry run, then pass confirm='{PURGE_CONFIRM}')"
        )
    if expected_files is not None and expected_files != plan["files"]:
        raise RuntimeError(
            f"purge files changed ({expected_files} reviewed, {plan['files']} now); "
            "review the dry run again"
        )

    entries = plan["entries"]
    if not entries:
        return {
            "dry_run": False,
            "files": 0,
            "images": 0,
            "bytes": 0,
            "raw": 0,
            "derivatives": 0,
            "deleted": [],
            "errors": [],
            "manifest": None,
            "log": None,
            "nas": plan["nas"],
        }

    # Re-check every hash right before deleting, so a file that changed after
    # the dry run stops the run instead of being deleted unseen.
    for entry in entries:
        path = Path(entry["path"])
        if not path.is_file():
            raise RuntimeError(f"refusing to purge: {entry['relative']} vanished; review again")
        if _sha256_file(path) != entry["sha256"]:
            raise RuntimeError(
                f"refusing to purge: {entry['relative']} changed since the dry run; review again"
            )

    deleted: list[dict[str, Any]] = []
    errors: list[str] = []
    for entry in entries:
        path = Path(entry["path"])
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{entry['relative']}: {exc}")
            continue
        deleted.append(entry)

    deleted_raw_names = {
        Path(e["path"]).name for e in deleted if e["kind"] == "raw"
    }
    _refresh_after_purge(session, deleted_raw_names)

    created_at = _iso(now_ts)
    bytes_freed = sum(e["bytes"] for e in deleted)
    manifest = {
        "version": 1,
        "session": session.name,
        "session_path": str(session.root()),
        "created_at": created_at,
        "confirmed": PURGE_CONFIRM,
        "cooling_off_days": plan["cooling_off_days"],
        "cooling_off_source": plan["cooling_off_source"],
        "images": len({e["stem"] for e in deleted}),
        "files": len(deleted),
        "bytes_freed": bytes_freed,
        "entries": deleted,
        "errors": errors,
        "nas": plan["nas"],
    }
    session.logs_dir().mkdir(parents=True, exist_ok=True)
    manifest_path = session.logs_dir() / f"{PURGE_MANIFEST_PREFIX}{int(now_ts)}.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    with (session.logs_dir() / PURGE_LOG).open("a", encoding="utf-8") as handle:
        handle.write(
            f"[{created_at}] purge rejected masters files={manifest['files']} "
            f"images={manifest['images']} bytes_freed={bytes_freed} "
            f"cooling_off_days={plan['cooling_off_days']} "
            f"({plan['cooling_off_source']}) nas_deleted=0 manifest={manifest_path.name}\n"
        )

    return {
        "dry_run": False,
        "files": len(deleted),
        "images": manifest["images"],
        "bytes": bytes_freed,
        "raw": sum(1 for e in deleted if e["kind"] == "raw"),
        "derivatives": sum(1 for e in deleted if e["kind"] != "raw"),
        "deleted": [e["relative"] for e in deleted],
        "errors": errors,
        "manifest": str(manifest_path),
        "log": str(session.logs_dir() / PURGE_LOG),
        "nas": plan["nas"],
    }


def format_hygiene_human(report: dict[str, Any]) -> str:
    frames = report["frames"]
    eligible = report["purge_eligible"]
    kept = report["kept_raws"]
    undecided = report["undecided"]
    lines = [
        (
            f"hygiene: cooling-off={report['cooling_off_days']}d "
            f"({report['cooling_off_source']})"
        ),
        (
            f"frames:  total={frames['total']} kept={frames['kept']} "
            f"rejected={frames['rejected']} undecided={frames['undecided']}"
        ),
        f"undecided:      count={undecided['count']} bytes={undecided['bytes']}",
        f"purge-eligible: count={eligible['count']} bytes={eligible['bytes']}",
        f"kept-raws:      count={kept['count']} bytes={kept['bytes']}",
        f"keepers_exported: {report['keepers_exported']}",
        f"kept RAW place: {report['kept_raw_placement']['path']}",
    ]
    for reason in report["blocked"]:
        lines.append(f"blocked: {reason}")
    return "\n".join(lines)


def format_purge_human(result: dict[str, Any]) -> str:
    if result.get("dry_run"):
        lines = [
            (
                f"purge dry run: cooling-off={result['cooling_off_days']}d "
                f"({result['cooling_off_source']}) "
                f"keepers_exported={result['keepers_exported']}"
            ),
            (
                f"eligible: images={result['images']} files={result['files']} "
                f"bytes={result['bytes']}"
            ),
        ]
        for entry in result["entries"]:
            lines.append(
                f"  delete {entry['relative']} bytes={entry['bytes']} "
                f"sha256={entry['sha256'][:12]}… kind={entry['kind']}"
            )
        for item in result["waiting"]:
            lines.append(
                f"  wait   {item['stem']} reason={item['reason']} "
                f"eligible_at={item['eligible_at'] or '—'}"
            )
        for reason in result["blocked"]:
            lines.append(f"blocked: {reason}")
        if result["nas"]["targets"]:
            lines.append("nas targets (deliberate deletion sync only):")
            lines.extend(f"  {target}" for target in result["nas"]["targets"])
        return "\n".join(lines)
    return (
        f"purged rejected masters: images={result['images']} files={result['files']} "
        f"bytes_freed={result['bytes']} manifest={result.get('manifest') or '—'} "
        f"nas_deleted=0"
    )
