"""Machine sharpness hints for catalog rows (GSD-88).

The score is the variance of a 3x3 Laplacian edge filter on a grayscale copy
scaled so its long edge is at most 512 px with the photo shape kept.  Sharp frames keep strong edges and score
higher; soft, out-of-focus or shaken frames score low.  It is a hint only:
a person still marks keep or reject, and scoring never changes a cull mark.

Two shell backends keep the package dependency-free:

* ImageMagick (``magick`` or ``convert``) when installed, as the plan asks.
* ``ffmpeg`` as a fallback on machines without ImageMagick (this Mac).  It
  decodes a scaled grayscale frame and the Laplacian runs in plain Python.

ImageMagick is tried first whenever it exists; the backend name is stored on
the catalog row so a score can be traced back to the tool that made it.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .catalog import (
    SHARPNESS_SOFT_THRESHOLD,
    catalog_library,
    set_sharpness,
    utc_now_iso,
)
from .config import UserConfig

SCORE_LONG_EDGE = 512
SCORE_TIMEOUT = 30.0
FFMPEG_EDGE = 512
NATIVE_EDGE = 512

#: Frame classes a camera or phone writes as still photos.  Video rows are
#: skipped: the score means nothing for them and decoding is slow.
SCORABLE_FRAME_CLASSES = frozenset({"raw", "jpeg", "tiff", "png", "heic", "image"})


def soft_threshold_for(cfg: UserConfig | None) -> float:
    """The soft line from config, or the catalog default when absent."""
    value = getattr(cfg, "sharpness_soft_threshold", None) if cfg is not None else None
    if value is None:
        return float(SHARPNESS_SOFT_THRESHOLD)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(SHARPNESS_SOFT_THRESHOLD)
    if not math.isfinite(number):
        return float(SHARPNESS_SOFT_THRESHOLD)
    return number


class SharpnessError(Exception):
    """The image could not be scored."""


class SharpnessUnavailable(SharpnessError):
    """No usable scoring tool (ImageMagick or ffmpeg) is installed."""


def _which(name: str, cfg: UserConfig | None = None) -> str | None:
    if cfg is not None:
        found = (cfg.tools or {}).get(name)
        if found:
            return str(found)
    return shutil.which(name)


def _tool_exe(name: str, cfg: UserConfig | None, which: Any) -> str | None:
    """Resolve one tool; a custom ``which`` takes just the tool name."""
    if which is _which:
        return _which(name, cfg)
    found = which(name)
    if found:
        return str(found)
    if cfg is not None:
        found = (cfg.tools or {}).get(name)
        if found:
            return str(found)
    return None


def scoring_backend(
    cfg: UserConfig | None = None, *, which: Any = _which
) -> tuple[str, str] | None:
    """Return ``(backend, executable)`` for the first usable tool, else None."""
    for name in ("magick", "convert"):
        exe = _tool_exe(name, cfg, which)
        if exe:
            return name, exe
    exe = _tool_exe("ffmpeg", cfg, which)
    if exe:
        return "ffmpeg", exe
    return None


def _parse_number(stdout: Any) -> float:
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else str(stdout)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise SharpnessError("tool produced no score")
    try:
        value = float(lines[-1])
    except ValueError as exc:
        raise SharpnessError(f"tool score is not a number: {lines[-1][:80]!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise SharpnessError("tool score is not a finite positive number")
    return value


def _magick_score(exe: str, image: Path, runner: Any) -> float:
    """Variance of a Laplacian filter via ImageMagick fx standard deviation."""
    cmd = [
        exe,
        str(image),
        "-auto-orient",
        "-colorspace",
        "Gray",
        "-resize",
        f"{SCORE_LONG_EDGE}x{SCORE_LONG_EDGE}>",
        "-define",
        "convolve:scale=!",
        "-morphology",
        "Convolve",
        "Laplacian:0",
        "-format",
        "%[fx:standard_deviation]",
        "info:",
    ]
    proc = runner(cmd, capture_output=True, timeout=SCORE_TIMEOUT, check=False)
    if getattr(proc, "returncode", 1) != 0 or not getattr(proc, "stdout", b""):
        detail = _proc_detail(proc, "ImageMagick")
        raise SharpnessError(f"ImageMagick failed: {detail}")
    # fx returns normalised 0..1 channel values; scale to 8-bit pixels so the
    # score is comparable with the ffmpeg backend (same variance units).
    sd = _parse_number(proc.stdout)
    return (sd * 255.0) ** 2


def laplacian_variance(raw: bytes, width: int, height: int) -> float:
    """Variance of a 3x3 Laplacian over an 8-bit grayscale buffer."""
    if width < 3 or height < 3 or len(raw) != width * height:
        raise SharpnessError("grayscale buffer does not match image size")
    total = 0.0
    total_sq = 0.0
    count = 0
    for y in range(1, height - 1):
        row = y * width
        for x in range(1, width - 1):
            i = row + x
            value = raw[i - 1] + raw[i + 1] + raw[i - width] + raw[i + width] - 4 * raw[i]
            total += value
            total_sq += value * value
            count += 1
    mean = total / count
    return max(0.0, total_sq / count - mean * mean)


def _ffprobe_exe(ffmpeg_exe: str, cfg: UserConfig | None) -> str | None:
    found = _which("ffprobe", cfg)
    if found:
        return found
    sibling = Path(ffmpeg_exe).with_name("ffprobe")
    return str(sibling) if sibling.is_file() else None


def _image_size(
    ffmpeg_exe: str, image: Path, cfg: UserConfig | None, runner: Any
) -> tuple[int, int] | None:
    """Width and height as stored, or None when ffprobe cannot tell us."""
    probe = _ffprobe_exe(ffmpeg_exe, cfg)
    if not probe:
        return None
    cmd = [
        probe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0",
        str(image),
    ]
    try:
        proc = runner(cmd, capture_output=True, timeout=SCORE_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    stdout = getattr(proc, "stdout", b"")
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else str(stdout)
    numbers = re.findall(r"\d+", text)
    if len(numbers) < 2:
        return None
    width, height = int(numbers[0]), int(numbers[1])
    if width < 2 or height < 2:
        return None
    return width, height


def _fit_dims(width: int, height: int, edge: int) -> tuple[int, int]:
    """Long edge capped at ``edge``, shape kept (like ImageMagick ``512x512>``)."""
    longest = max(width, height)
    if longest <= edge:
        return width, height
    scale = edge / longest
    return max(2, round(width * scale)), max(2, round(height * scale))


def _ffmpeg_score(
    exe: str, image: Path, runner: Any, *, cfg: UserConfig | None = None
) -> float:
    width = height = FFMPEG_EDGE
    size = _image_size(exe, image, cfg, runner)
    if size is not None:
        width, height = _fit_dims(size[0], size[1], FFMPEG_EDGE)
    cmd = [
        exe,
        "-v",
        "error",
        "-noautorotate",
        "-i",
        str(image),
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:{height}:flags=bilinear,format=gray",
        "-f",
        "rawvideo",
        "-",
    ]
    proc = runner(cmd, capture_output=True, timeout=SCORE_TIMEOUT, check=False)
    if getattr(proc, "returncode", 1) != 0:
        raise SharpnessError(f"ffmpeg failed: {_proc_detail(proc, 'ffmpeg')}")
    raw = getattr(proc, "stdout", b"")
    if isinstance(raw, str):
        raw = raw.encode("latin-1", "replace")
    if not raw:
        raise SharpnessError(f"ffmpeg produced no pixels: {_proc_detail(proc, 'ffmpeg')}")
    return laplacian_variance(raw, width, height)


def _proc_detail(proc: Any, label: str) -> str:
    stderr = getattr(proc, "stderr", b"")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    text = " ".join(str(stderr or "").split())[:200]
    code = getattr(proc, "returncode", "?")
    return f"{label} exit {code}" + (f": {text}" if text else "")


def score_image(
    cfg: UserConfig | None,
    image: str | Path,
    *,
    runner: Any = subprocess.run,
    which: Any = _which,
) -> dict[str, Any]:
    """Score one proof JPEG; returns ``{"score", "backend"}``."""
    path = Path(image).expanduser()
    if not path.is_file():
        raise SharpnessError(f"proof image not found: {path}")
    tried: list[str] = []
    for name in ("magick", "convert"):
        exe = _tool_exe(name, cfg, which)
        if not exe:
            continue
        try:
            score = _magick_score(str(exe), path, runner)
        except (OSError, subprocess.SubprocessError, SharpnessError) as exc:
            tried.append(f"{name}: {exc}")
            continue
        return {"score": round(float(score), 3), "backend": name}
    exe = _tool_exe("ffmpeg", cfg, which)
    if exe:
        try:
            score = _ffmpeg_score(str(exe), path, runner, cfg=cfg)
        except (OSError, subprocess.SubprocessError, SharpnessError) as exc:
            tried.append(f"ffmpeg: {exc}")
        else:
            return {"score": round(float(score), 3), "backend": "ffmpeg"}
    if tried:
        raise SharpnessUnavailable("no scoring tool worked: " + "; ".join(tried))
    raise SharpnessUnavailable(
        "no scoring tool found: install ImageMagick (magick) or ffmpeg"
    )


def local_proof_for_row(row: dict[str, Any]) -> Path | None:
    """Session proof JPEG for a catalog row, when the session sits locally."""
    session_ref = row.get("session_ref")
    if not session_ref:
        return None
    name = row.get("filename") or row.get("relative_path") or ""
    stem = Path(str(name)).stem
    if not stem:
        return None
    proof_dir = Path(str(session_ref)) / "proof" / "neutral"
    for candidate in (proof_dir / f"{stem}.jpg", proof_dir / f"{stem}.JPG"):
        if candidate.is_file():
            return candidate
    return None


def score_row(
    cfg: UserConfig,
    row: dict[str, Any],
    *,
    runner: Any = subprocess.run,
    which: Any = _which,
    thumb_provider: Any = None,
    temp_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Score one catalog row from its session proof or its cached preview.

    A session proof JPEG is used when it is local.  Otherwise the same 1024 px
    preview the library shows is materialised through ``thumbs.thumb_for``
    (local file, SSH pull from the NAS, or embedded RAW preview).
    """
    source = str(row.get("source") or "")
    rel = str(row.get("relative_path") or "")
    proof = local_proof_for_row(row)
    if proof is not None:
        result = score_image(cfg, proof, runner=runner, which=which)
        return {**result, "used": "proof"}

    if thumb_provider is None:
        from . import thumbs

        thumb_provider = thumbs.thumb_for
    thumb = thumb_provider(cfg, source, rel, edge=NATIVE_EDGE)
    if thumb.get("placeholder") or not thumb.get("body"):
        raise SharpnessError(
            f"no proof image for {rel}: {thumb.get('reason') or 'placeholder'}"
        )
    with tempfile.NamedTemporaryFile(
        prefix="score-",
        suffix=".jpg",
        dir=str(temp_dir) if temp_dir else None,
        delete=False,
    ) as handle:
        handle.write(thumb["body"])
        tmp_path = Path(handle.name)
    try:
        result = score_image(cfg, tmp_path, runner=runner, which=which)
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass
    return {**result, "used": "preview"}


def score_catalog(
    cfg: UserConfig,
    *,
    db_path: str | Path | None = None,
    source: str | None = None,
    month: str | None = None,
    month_day: str | None = None,
    filename: str | None = None,
    frame_class: str | None = None,
    state: str = "all",
    limit: int = 60,
    rescore: bool = False,
    runner: Any = subprocess.run,
    which: Any = _which,
    thumb_provider: Any = None,
    progress: Any = None,
) -> dict[str, Any]:
    """Score up to ``limit`` catalog rows and store each score on its row.

    Rows that already carry a score are skipped unless ``rescore`` is true.
    The same filters as the library view apply, so a month or source can be
    scored in bites.  Failures are reported per row, never as a crash.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit wants an integer") from exc
    if limit < 1 or limit > 2000:
        raise ValueError("limit must be between 1 and 2000")
    if frame_class and str(frame_class).strip().lower() == "video":
        raise ValueError("sharpness scores photos, not video")
    threshold = soft_threshold_for(cfg)
    backend = scoring_backend(cfg, which=which)
    if backend is None:
        raise SharpnessUnavailable(
            "no scoring tool found: install ImageMagick (magick) or ffmpeg"
        )
    db = Path(db_path).expanduser() if db_path is not None else Path(cfg.catalog_path).expanduser()
    page_size = 200
    page = 1
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    seen = 0
    scanned_pages = 0
    while len(results) < limit:
        payload = catalog_library(
            db,
            source=source,
            month=month,
            month_day=month_day,
            filename=filename,
            frame_class=frame_class,
            state=state,
            page=page,
            page_size=page_size,
        )
        if not payload.get("initialized"):
            raise ValueError("catalog is not initialized")
        frames = payload["frames"]
        if not frames:
            break
        scanned_pages += 1
        for frame in frames:
            if len(results) >= limit:
                break
            if (frame.get("frame_class") or "") not in SCORABLE_FRAME_CLASSES:
                continue
            if not rescore and frame.get("sharpness") is not None:
                continue
            seen += 1
            try:
                scored = score_row(
                    cfg,
                    frame,
                    runner=runner,
                    which=which,
                    thumb_provider=thumb_provider,
                )
                stored = set_sharpness(
                    db,
                    source=frame["source"],
                    relative_path=frame["relative_path"],
                    score=scored["score"],
                    backend=scored["backend"],
                )
            except (SharpnessError, ValueError, OSError) as exc:
                failures.append(
                    {
                        "source": frame["source"],
                        "relative_path": frame["relative_path"],
                        "error": str(exc),
                    }
                )
                if progress is not None:
                    progress(seen, limit, f"failed {frame['relative_path']}: {exc}")
                continue
            entry = {
                **stored,
                "filename": frame.get("filename"),
                "used": scored.get("used"),
            }
            results.append(entry)
            if progress is not None:
                progress(seen, limit, f"{entry['sharpness']:.1f} {frame['relative_path']}")
        if not payload.get("has_more"):
            break
        page += 1
    return {
        "path": str(db),
        "filters": {
            "source": source,
            "month": month,
            "month_day": month_day,
            "filename": filename,
            "frame_class": frame_class,
            "state": state,
        },
        "limit": limit,
        "rescore": bool(rescore),
        "backend": backend[0],
        "soft_threshold": threshold,
        "attempted": seen,
        "scored": len(results),
        "failed": failures,
        "pages_read": scanned_pages,
        "scored_at": utc_now_iso(),
        "results": results,
    }


def format_score_summary(payload: dict[str, Any]) -> str:
    lines = [
        f"catalog:  {payload['path']}",
        (
            f"sharpness: scored={payload['scored']} failed={len(payload['failed'])} "
            f"attempted={payload['attempted']} backend={payload['backend']} "
            f"soft<{payload['soft_threshold']}"
        ),
    ]
    for entry in payload["results"]:
        flag = " (looks soft)" if entry["sharpness"] < payload["soft_threshold"] else ""
        lines.append(f"  {entry['sharpness']:8.1f}  {entry['relative_path']}{flag}")
    for failure in payload["failed"]:
        lines.append(f"  FAILED  {failure['relative_path']}: {failure['error']}")
    return "\n".join(lines)
