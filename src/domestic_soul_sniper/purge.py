"""Preview and permanently remove rejected images from a session.

A rejected frame is removed everywhere: its RAW, its proof, and every graded
and exported variant (mono + color in a dual-variant session).
"""

from __future__ import annotations

import time
from pathlib import Path

from .session import Session, frame_stem, list_jpegs, save_session


def _base_stem(path: Path) -> str:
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
