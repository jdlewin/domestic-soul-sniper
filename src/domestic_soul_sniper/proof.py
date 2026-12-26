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


def _ffmpeg(cfg: UserConfig) -> str | None:
    return cfg.tools.get("ffmpeg") or shutil.which("ffmpeg")


def _is_jpeg(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0 and path.read_bytes()[:2] == b"\xff\xd8"
    except OSError:
        return False


def convert_phone_photo(
    src: Path, dest: Path, *, ffmpeg: str | None = None, long_edge: int | None = 2048
) -> Path:
    """HEIC/HEIF -> JPEG with ffmpeg (GSD-87; replaces macOS-only sips).

    Two passes, mirroring ``thumbs._ffmpeg_decode``: a plain first-frame
    decode (no filters — HEIF tile-grid streams reject simple filtergraphs,
    and ffmpeg composes the grid and applies display-matrix rotation
    itself), then an optional no-upscale resize of the decoded JPEG.
    Raises RuntimeError when ffmpeg is missing or either pass fails.
    """
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError(
            "ffmpeg is required to decode HEIC photos; install ffmpeg "
            "(available on macOS and Linux)"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    decoded = dest.parent / f".{dest.stem}.decoded.jpg"
    try:
        decode = [
            exe, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-frames:v", "1", "-q:v", "2", str(decoded),
        ]
        try:
            proc = subprocess.run(
                decode, capture_output=True, text=True, timeout=120, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"ffmpeg failed for {src.name}: {exc}") from exc
        if proc.returncode != 0 or not _is_jpeg(decoded):
            raise RuntimeError(
                f"ffmpeg failed for {src.name}: {(proc.stderr or proc.stdout).strip()[:300]}"
            )
        if not long_edge:
            shutil.move(str(decoded), str(dest))
            return dest
        resize = [
            exe, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(decoded),
            "-vf", f"scale='min({int(long_edge)},iw)':-2",
            "-q:v", "3", str(dest),
        ]
        try:
            proc = subprocess.run(
                resize, capture_output=True, text=True, timeout=120, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"ffmpeg resize failed for {src.name}: {exc}") from exc
        if proc.returncode != 0 or not _is_jpeg(dest):
            raise RuntimeError(
                f"ffmpeg resize failed for {src.name}: "
                f"{(proc.stderr or proc.stdout).strip()[:300]}"
            )
        return dest
    finally:
        if decoded.exists():
            decoded.unlink()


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
    ffmpeg_exe = _ffmpeg(cfg) if phone_files else None
    for src in phone_files:
        produced.append(
            convert_phone_photo(src, out_dir / f"{src.stem}.jpg", ffmpeg=ffmpeg_exe)
        )
    (session.logs_dir() / "proof.log").write_text(
        f"previews: extracted={len(produced) - len(phone_files)} "
        f"phone_ffmpeg={len(phone_files)} missing={len(missing)} of {len(raws)}\n",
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

