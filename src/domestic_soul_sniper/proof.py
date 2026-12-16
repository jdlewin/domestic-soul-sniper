"""Fast proof generation via embedded previews, RT fallback."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .config import UserConfig
from .engines import rawtherapee as rt
from .paths import recipe_pp3
from .session import Session, save_session


def _exiftool(cfg: UserConfig) -> str | None:
    return cfg.tools.get("exiftool") or shutil.which("exiftool")


def extract_previews(
    inputs: list[Path], output_dir: Path, exiftool: str | None = None
) -> tuple[list[Path], list[Path]]:
    """Extract embedded PreviewImage JPEGs in a single exiftool spawn.

    Returns (produced, missing). Produced files are named <stem>.jpg.
    Missing = inputs with no extractable preview (caller falls back to RT).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    if not inputs:
        return [], []
    et = exiftool or shutil.which("exiftool")
    if not et:
        return [], list(inputs)
    # -w %f.jpg writes <basename>.jpg into output_dir; -overwrite avoids prompts.
    cmd = [et, "-q", "-b", "-PreviewImage", "-w", str(output_dir / "%f.jpg"), "-overwrite_original"]
    cmd.extend(str(p) for p in inputs)
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return [], list(inputs)
    produced: list[Path] = []
    missing: list[Path] = []
    for src in inputs:
        for ext in (".jpg", ".JPG"):
            cand = output_dir / f"{src.stem}{ext}"
            if cand.is_file() and cand.stat().st_size > 0:
                produced.append(cand)
                break
        else:
            missing.append(src)
    return produced, missing


def run_proof(
    cfg: UserConfig, session: Session, *, selects_only: bool = False,
    use_rt_fallback: bool = True,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Session:
    if selects_only and session.select_stems() is not None:
        raws = session.target_raws()
    else:
        raws = session.list_raws()
    if not raws:
        raise FileNotFoundError(f"No RAF in {session.raw_dir()}")

    out_dir = session.proof_neutral_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    et = _exiftool(cfg)
    if progress_cb:
        progress_cb(0, len(raws), "extracting embedded proofs")
    produced, missing = extract_previews(raws, out_dir, exiftool=et)
    if progress_cb:
        progress_cb(len(produced), len(raws), "extracted embedded proofs")
    (session.logs_dir() / "proof.log").write_text(
        f"previews: extracted={len(produced)} missing={len(missing)} of {len(raws)}\n",
        encoding="utf-8",
    )

    if missing and use_rt_fallback:
        base = recipe_pp3("base-neutral-xe3")
        cli = cfg.tools.get("rawtherapee-cli")
        rt_produced = rt.process(
            inputs=missing,
            output_dir=out_dir,
            pp3_files=[base],
            cli=cli,
            jpeg_quality=85,
            fast=True,
            log_path=session.logs_dir() / "proof-rt-fallback.log",
            progress=(lambda done, total: progress_cb(
                len(produced) + done, len(raws), "rendering fallback proofs"
            )) if progress_cb else None,
        )
        produced = produced + rt_produced

    session.counts["proof_neutral"] = len(produced)
    session.counts["proof_rt_fallback"] = len(missing) if use_rt_fallback else 0
    session.stages.proofed = True
    save_session(session)
    tag_proof_metadata(cfg, session, produced)
    return session


def tag_proof_metadata(
    cfg: UserConfig, session: Session, files: list[Path] | None = None
) -> int:
    """Apply date correction shoot-wide and GPS/keywords only per frame."""
    from .meta import gps_args, offset_shift_args

    targets = files if files is not None else sorted(
        session.proof_neutral_dir().glob("*.jpg")
    ) + sorted(session.proof_neutral_dir().glob("*.JPG"))
    if not targets:
        return 0
    et = _exiftool(cfg)
    if not et:
        return 0
    updated = 0
    logs = []
    args = offset_shift_args(int(getattr(session, "dt_offset_seconds", 0) or 0))
    if args:
        cmd = [et, "-overwrite_original", "-P", "-q", *args, *(str(p) for p in targets)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            logs.append((proc.stdout or "") + (proc.stderr or ""))
            if proc.returncode == 0:
                updated += len(targets)
        except FileNotFoundError:
            return 0

    gps_groups: dict[str, list[Path]] = {}
    keyword_groups: dict[tuple[str, ...], list[Path]] = {}
    for proof in targets:
        gps = session.frame_gps.get(proof.stem)
        if gps:
            gps_groups.setdefault(gps, []).append(proof)
        tags = session.frame_keywords.get(proof.stem)
        if tags is not None:
            keyword_groups.setdefault(tuple(tags), []).append(proof)
    for gps, group in gps_groups.items():
        cmd = [et, "-overwrite_original", "-P", "-q", *gps_args(gps), *(str(p) for p in group)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        logs.append((proc.stdout or "") + (proc.stderr or ""))
        if proc.returncode == 0:
            updated += len(group)
    for tags, group in keyword_groups.items():
        cmd = [et, "-overwrite_original", "-P", "-q"]
        if tags:
            joined = ", ".join(tags)
            cmd.extend(["-sep", ", ", f"-Keywords={joined}", f"-Subject={joined}"])
        else:
            cmd.extend(["-Keywords=", "-Subject="])
        cmd.extend(str(p) for p in group)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        logs.append((proc.stdout or "") + (proc.stderr or ""))
        if proc.returncode == 0:
            updated += len(group)
    (session.logs_dir() / "proof-meta.log").write_text(
        f"updated={updated} offset={getattr(session, 'dt_offset_seconds', 0)} "
        f"frame_gps={len(gps_groups)} frame_keyword_groups={len(keyword_groups)}\n"
        + "\n".join(logs), encoding="utf-8",
    )
    return updated

