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


def _sips(cfg: UserConfig) -> str | None:
    return cfg.tools.get("sips") or shutil.which("sips")


def _max_dimension(sips: str, src: Path) -> int:
    """Longest edge in pixels via ``sips -g``; 0 when it cannot be read."""
    proc = subprocess.run(
        [sips, "-g", "pixelWidth", "-g", "pixelHeight", str(src)],
        capture_output=True,
        text=True,
        check=False,
    )
    sizes = []
    for line in (proc.stdout or "").splitlines():
        if ":" in line:
            value = line.split(":", 1)[1].strip()
            if value.isdigit():
                sizes.append(int(value))
    return max(sizes) if sizes else 0


def convert_phone_photo(
    src: Path, dest: Path, *, sips: str | None = None, long_edge: int | None = 2048
) -> Path:
    """HEIC/HEIF -> JPEG with the Mac's sips tool (GSD-87).

    sips is the only HEIC decoder in this repo, and it only runs on macOS.
    Raises RuntimeError with that reason when it is missing or fails.
    """
    exe = sips or shutil.which("sips")
    if not exe:
        raise RuntimeError(
            "sips is required to decode HEIC photos and only runs on macOS; "
            "run this step on a Mac or convert the folder to JPEG first"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "-s", "format", "jpeg"]
    # sips -Z upscales small images; only pass it when the source is larger.
    if long_edge and _max_dimension(exe, src) > long_edge:
        cmd.extend(["-Z", str(long_edge)])
    cmd.extend([str(src), "--out", str(dest)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"sips failed for {src.name}: {proc.stderr or proc.stdout}")
    return dest


def jpeg_dimensions(path: Path) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF marker, or None when it is not one.

    Reads the header only — no dependency on exiftool/ImageMagick.
    """
    try:
        with open(path, "rb") as fh:
            if fh.read(2) != b"\xff\xd8":
                return None
            while True:
                byte = fh.read(1)
                while byte and byte != b"\xff":
                    byte = fh.read(1)
                while byte == b"\xff":
                    byte = fh.read(1)
                if not byte:
                    return None
                marker = byte[0]
                # Standalone markers (SOI, TEM, RST0-7) carry no length field.
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                if marker == 0xD9:
                    return None
                seg = fh.read(2)
                if len(seg) < 2:
                    return None
                length = int.from_bytes(seg, "big")
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    body = fh.read(5)
                    if len(body) < 5:
                        return None
                    height = int.from_bytes(body[1:3], "big")
                    width = int.from_bytes(body[3:5], "big")
                    return width, height
                fh.seek(length - 2, 1)
    except OSError:
        return None


def extract_previews(
    inputs: list[Path],
    output_dir: Path,
    exiftool: str | None = None,
    tag: str = "PreviewImage",
) -> tuple[list[Path], list[Path]]:
    """Extract embedded PreviewImage JPEGs in a single exiftool spawn.

    Returns (produced, missing). Produced files are named <stem>.jpg.
    Missing = inputs with no extractable preview (caller falls back to RT).
    ``tag`` picks another embedded JPEG tag (e.g. ``JpgFromRaw`` for NEF).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    if not inputs:
        return [], []
    et = exiftool or shutil.which("exiftool")
    if not et:
        return [], list(inputs)
    # -w %f.jpg writes <basename>.jpg into output_dir; -overwrite avoids prompts.
    cmd = [et, "-q", "-b", f"-{tag}", "-w", str(output_dir / "%f.jpg"), "-overwrite_original"]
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
        raise FileNotFoundError(f"No photos in {session.raw_dir()}")

    from .import_card import is_phone_photo

    camera_files = [p for p in raws if not is_phone_photo(p)]
    phone_files = [p for p in raws if is_phone_photo(p)]

    out_dir = session.proof_neutral_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    et = _exiftool(cfg)
    if progress_cb:
        progress_cb(0, len(raws), "extracting embedded proofs")
    if camera_files:
        produced, missing = extract_previews(camera_files, out_dir, exiftool=et)
    else:
        produced, missing = [], []
    if progress_cb:
        progress_cb(len(produced), len(raws), "extracted embedded proofs")
    sips = _sips(cfg) if phone_files else None
    for src in phone_files:
        produced.append(
            convert_phone_photo(src, out_dir / f"{src.stem}.jpg", sips=sips)
        )
    (session.logs_dir() / "proof.log").write_text(
        f"previews: extracted={len(produced) - len(phone_files)} "
        f"phone_sips={len(phone_files)} missing={len(missing)} of {len(raws)}\n",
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

