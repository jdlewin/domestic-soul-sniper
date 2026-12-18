"""Preview and permanently remove rejected images from a session."""

from __future__ import annotations

import time
from pathlib import Path

from .session import Session, save_session


def _base_stem(path: Path) -> str:
    return path.stem.removesuffix("_print").removesuffix("_web")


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
        "proofs": session.proof_neutral_dir(),
        "graded": session.graded_dir(),
        "print": session.export_print_dir(),
        "web": session.export_web_dir(),
    }
    for kind, directory in directories.items():
        if not directory.is_dir():
            continue
        groups[kind] = [
            p
            for p in sorted(directory.iterdir())
            if p.is_file()
            and p.suffix.lower() in (".jpg", ".jpeg")
            and _matches_reject(session, p, rejected)
        ]
    return groups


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
    session.counts.update(
        {
            "raw": len(session.list_raws()),
            "proof_neutral": len(list(session.proof_neutral_dir().glob("*.jpg")))
            + len(list(session.proof_neutral_dir().glob("*.JPG"))),
            "graded": len(list(session.graded_dir().glob("*.jpg")))
            + len(list(session.graded_dir().glob("*.JPG"))),
            "export_print": len(list(session.export_print_dir().glob("*.jpg")))
            + len(list(session.export_print_dir().glob("*.JPG"))),
            "export_web": len(list(session.export_web_dir().glob("*.jpg")))
            + len(list(session.export_web_dir().glob("*.JPG"))),
        }
    )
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
