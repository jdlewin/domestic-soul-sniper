"""Catalog-row thumbnails for the date strip and On This Day (GSD-320).

One endpoint (``GET /api/thumb?source=...&path=...``) serves a small JPEG for
any row in the catalog:

* The row must exist in ``files``; the request never takes a filesystem path.
* Cache: ``<cache>/thumbs/<sha256(source|relative_path|size_bytes)>.jpg``,
  long edge about 320 px, under 200 KB.  A JSON sidecar records the source
  dimensions and how the preview was made.
* On a miss the original is read locally when the source root is on this
  machine, otherwise pulled read-only over SSH from ``cfg.nas_host``.
* RAW frames use the camera's embedded preview (PreviewImage, then
  JpgFromRaw), JPG/PNG/TIFF originals are resized directly.  Videos get a
  representative frame extracted with ffmpeg; other non-images keep a
  placeholder tile.
* Anything that cannot make a thumbnail yields a placeholder SVG tile with
  the filename, logged to ``placeholder-log.jsonl``.  A bad request (unknown
  row, traversal path) is a ThumbRequestError, which the web layer maps to
  400.  Never a 500 and never a broken image.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from . import proof
from .catalog import _inspect, connect
from .config import UserConfig

THUMB_EDGE = 320
#: Fullscreen preview tier (GSD-346 follow-up): sharp enough to review frames
#: full-screen on the 2160p/4K boxes; the small filmstrip tiles stay 320.
LARGE_EDGE = 2560
MAX_EDGE = 2560
MIN_SOURCE_EDGE = 160
MAX_BYTES = 200 * 1024
#: Byte cap scales with the edge — a 2560px preview cannot live inside 200 KB.
MAX_BYTES_BY_EDGE = {THUMB_EDGE: 200 * 1024, LARGE_EDGE: 1500 * 1024}
RESIZE_QUALITIES = (80, 70, 60, 45)
REMOTE_TIMEOUT = 45.0
RESIZE_TIMEOUT = 30.0
VIDEO_FRAME_TIMEOUT = 60.0
VIDEO_RANGE_TIMEOUT = 120.0
SSH_CONNECT_TIMEOUT = 10
JPEG_MAGIC = b"\xff\xd8"
# Remote videos: pull whole files only up to this size; larger MOV/MP4
# thumbnails are made from a spliced head+moov range read instead.
REMOTE_VIDEO_PULL_MAX_BYTES = 64 * 1024 * 1024
VIDEO_HEAD_BYTES = 32 * 1024 * 1024
VIDEO_TAIL_SIZES = (8 * 1024 * 1024, 32 * 1024 * 1024, 128 * 1024 * 1024)

_IMAGE_CLASSES = {"jpeg", "raw", "tiff", "png", "heic", "image", "video"}
_KEYS_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


class ThumbRequestError(ValueError):
    """The request is not a usable catalog row (web layer answers 400)."""


def max_bytes_for(edge: int) -> int:
    """Per-tier byte budget: small tiles stay lean, fullscreen previews breathe."""
    if edge in MAX_BYTES_BY_EDGE:
        return MAX_BYTES_BY_EDGE[edge]
    return max(MAX_BYTES, int(1500 * 1024 * min(edge, MAX_EDGE) / LARGE_EDGE))


def thumb_cache_dir() -> Path:
    override = os.environ.get("DOMESTIC_SOUL_SNIPER_THUMB_CACHE")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".cache"
    return root / "domestic-soul-sniper" / "thumbs"


def thumb_key(source: str, relative_path: str, size_bytes: int | None) -> str:
    text = f"{source}|{relative_path}|{int(size_bytes or 0)}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def thumb_url(source: str, relative_path: str, *, edge: int | None = None) -> str:
    query = urlencode({"source": source, "path": relative_path})
    if edge is not None:
        query += f"&edge={int(edge)}"
    return "/api/thumb?" + query


def _clean_relative(relative_path: str) -> str:
    rel = str(relative_path or "")
    if not rel or "\x00" in rel or "\\" in rel or len(rel) > 1024:
        raise ThumbRequestError("bad thumbnail path")
    parts = rel.split("/")
    if rel.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ThumbRequestError("bad thumbnail path")
    return rel


def _row_and_root(
    cfg: UserConfig, source: str, relative_path: str
) -> tuple[dict[str, Any], str | None]:
    rel = _clean_relative(relative_path)
    db_path = Path(cfg.catalog_path).expanduser()
    _, version, _ = _inspect(db_path)
    if version is None:
        raise ThumbRequestError("catalog is not initialized")
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT source, relative_path, filename, folder, frame_class, "
            "size_bytes, is_stub FROM files WHERE source = ? AND relative_path = ?",
            (source, rel),
        ).fetchone()
        if row is None:
            raise ThumbRequestError("path is not a catalog row")
        root_row = conn.execute(
            "SELECT root_path FROM scan_runs WHERE source = ? AND root_path IS NOT NULL "
            "AND root_path NOT LIKE 'shard:%' ORDER BY started_at DESC, id DESC LIMIT 1",
            (source,),
        ).fetchone()
    finally:
        conn.close()
    root = str(root_row["root_path"]).rstrip("/") if root_row and root_row["root_path"] else None
    return dict(row), root


def _local_source_file(source_root: str, relative_path: str) -> Path | None:
    root = Path(source_root).expanduser()
    if not root.is_absolute():
        return None
    try:
        base = root.resolve()
        candidate = (base / relative_path).resolve()
        candidate.relative_to(base)
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_file() else None


def _ssh_argv(host: str, remote_path: str) -> list[str]:
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
        host,
        "cat -- " + shlex.quote(remote_path),
    ]


def _remote_fetch(
    host: str, remote_path: str, dest: Path, timeout: float = REMOTE_TIMEOUT
) -> None:
    """Copy one remote file read-only onto ``dest`` (test seam)."""
    if not host:
        raise OSError("no NAS host configured")
    with dest.open("wb") as handle:
        proc = subprocess.run(
            _ssh_argv(host, remote_path),
            stdout=handle,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    if proc.returncode != 0 or dest.stat().st_size == 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise OSError(f"ssh {host} failed ({proc.returncode}): {detail}")


def _range_argv(host: str, remote_path: str, start: int, length: int) -> list[str]:
    """SSH argv streaming ``length`` bytes of a remote file from ``start``."""
    cmdline = (
        f"tail -c +{int(start) + 1} -- {shlex.quote(remote_path)}"
        f" | head -c {int(length)}"
    )
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
        host,
        cmdline,
    ]


def remote_range_argv(host: str, remote_path: str, start: int, length: int) -> list[str]:
    """Public seam for the web layer's video range streaming."""
    return _range_argv(host, remote_path, start, length)


def _remote_read_range(
    host: str,
    remote_path: str,
    start: int,
    length: int,
    timeout: float = VIDEO_RANGE_TIMEOUT,
) -> bytes:
    """Read one bounded byte range of a remote file over SSH (test seam)."""
    if length <= 0:
        return b""
    if not host:
        raise OSError("no NAS host configured")
    proc = subprocess.run(
        _range_argv(host, remote_path, start, length),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise OSError(f"ssh {host} range read failed ({proc.returncode}): {detail}")
    return proc.stdout[: int(length)]


def _find_moov_offset(
    segment: bytes, segment_start: int, file_size: int, *, require_end: bool
) -> int | None:
    """Offset of a plausible ``moov`` box inside a fetched file segment."""
    idx = segment.rfind(b"moov")
    while idx != -1:
        if idx >= 4:
            box_size = int.from_bytes(segment[idx - 4 : idx], "big")
            box_start = segment_start + idx - 4
            if box_size >= 8 and (
                not require_end or box_start + box_size == file_size
            ):
                return box_start
        idx = segment.rfind(b"moov", 0, idx)
    return None


def _spliced_remote_video(
    cfg: UserConfig, source_root: str, rel: str, size_bytes: int, work: Path
) -> Path | None:
    """Local sparse stand-in for a big remote MOV/MP4: real head bytes (the
    first samples) plus the real tail bytes (the ``moov`` box), at their
    original offsets.  ffmpeg can then seek to an early frame without
    pulling gigabytes.  Small files are simply pulled whole.
    """
    suffix = Path(rel).suffix or ".mov"
    remote_path = f"{source_root}/{rel}"
    dest = work / ("spliced" + suffix)
    try:
        if size_bytes <= REMOTE_VIDEO_PULL_MAX_BYTES:
            _remote_fetch(cfg.nas_host, remote_path, dest, timeout=VIDEO_RANGE_TIMEOUT)
            return dest if dest.is_file() and dest.stat().st_size > 0 else None
        head_len = min(size_bytes, VIDEO_HEAD_BYTES)
        head = _remote_read_range(cfg.nas_host, remote_path, 0, head_len)
        if not head:
            return None
        with dest.open("wb") as fh:
            fh.write(head)
            if _find_moov_offset(head, 0, size_bytes, require_end=False) is None:
                found = False
                for tail_size in VIDEO_TAIL_SIZES:
                    tail_len = min(size_bytes, tail_size)
                    tail = _remote_read_range(
                        cfg.nas_host, remote_path, size_bytes - tail_len, tail_len
                    )
                    if not tail:
                        continue
                    if (
                        _find_moov_offset(
                            tail, size_bytes - len(tail), size_bytes, require_end=True
                        )
                        is not None
                    ):
                        fh.seek(size_bytes - len(tail))
                        fh.write(tail)
                        found = True
                        break
                if not found:
                    return None
        return dest
    except Exception:  # noqa: BLE001 — caller turns this into a placeholder
        return None


def _extract_embedded_preview(
    cfg: UserConfig, src: Path, work: Path
) -> tuple[Path | None, str | None]:
    """Extract the camera's embedded preview JPEG from a RAW file."""
    exiftool = (cfg.tools or {}).get("exiftool") or shutil.which("exiftool")
    for tag in ("PreviewImage", "JpgFromRaw"):
        out_dir = work / f"embedded-{tag.lower()}"
        produced, _missing = proof.extract_previews(
            [src], out_dir, exiftool=exiftool, tag=tag
        )
        if produced:
            return produced[0], tag
    return None, None


def _resize_tool(cfg: UserConfig) -> tuple[str | None, str | None]:
    magick = (cfg.tools or {}).get("magick") or shutil.which("magick")
    if magick:
        return "magick", magick
    sips = shutil.which("sips")
    if sips:
        return "sips", sips
    return None, None


def _resize_jpeg(cfg: UserConfig, src: Path, dest: Path, edge: int) -> bool:
    """Resize ``src`` to a JPEG at most ``edge`` px on the long side.

    Uses ImageMagick when present (Linux box), else macOS ``sips``.  Tries
    lower JPEG qualities until the file is under MAX_BYTES.  Returns False
    when no tool is available or every attempt produced nothing.
    """
    tool, exe = _resize_tool(cfg)
    if tool is None or not exe:
        return False
    budget = max_bytes_for(edge)
    for quality in RESIZE_QUALITIES:
        if dest.exists():
            dest.unlink()
        if tool == "magick":
            cmd = [
                exe,
                str(src),
                "-auto-orient",
                "-thumbnail",
                f"{edge}x{edge}>",
                "-quality",
                str(quality),
                "-strip",
                f"jpeg:{dest}",
            ]
        else:
            cmd = [
                exe,
                "-Z",
                str(edge),
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                str(quality),
                str(src),
                "--out",
                str(dest),
            ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=RESIZE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if (
            proc.returncode == 0
            and dest.is_file()
            and dest.stat().st_size > 0
            and dest.read_bytes()[:2] == JPEG_MAGIC
        ):
            if dest.stat().st_size <= budget:
                return True
            # Lowest quality still over budget: keep this smallest valid JPEG
            # rather than falling through to a blank tile.
            if quality == RESIZE_QUALITIES[-1]:
                return True
        else:
            return False
    return False


def _ffmpeg_decode(cfg: UserConfig, src: Path, work: Path) -> tuple[Path | None, str | None]:
    """Decode a HEIC still to a full-size JPEG with ffmpeg.

    ImageMagick on Linux often ships without an HEIC delegate, so HEIC
    originals cannot go through ``_resize_jpeg`` directly. ffmpeg decodes
    the HEIF grid to one frame (the tiles are exposed as separate streams,
    so no filters — a plain first-frame decode composes the grid); the
    caller then resizes the JPEG with the usual resizer. Returns
    ``(None, None)`` when ffmpeg is missing or the decode fails, so the
    caller can fall back to the resizer (e.g. macOS ``sips``).
    """
    exe = (cfg.tools or {}).get("ffmpeg") or shutil.which("ffmpeg")
    if not exe:
        return None, None
    dest = work / "heic-decoded.jpg"
    cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(dest),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=RESIZE_TIMEOUT, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if (
        proc.returncode == 0
        and dest.is_file()
        and dest.stat().st_size > 0
        and dest.read_bytes()[:2] == JPEG_MAGIC
    ):
        return dest, "ffmpeg-heic"
    return None, None


def _ffmpeg_video_frame(
    cfg: UserConfig, src: Path, work: Path
) -> tuple[Path | None, str | None]:
    """Extract one representative frame (about 1s in) from a video file.

    Tries a 1-second seek first so poster frames are not black fades, then
    the first frame.  Returns ``(None, None)`` when ffmpeg is missing or
    the file cannot be decoded.
    """
    exe = (cfg.tools or {}).get("ffmpeg") or shutil.which("ffmpeg")
    if not exe:
        return None, None
    dest = work / "video-frame.jpg"
    for seek in (1.0, 0.0):
        if dest.exists():
            dest.unlink()
        cmd = [
            exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(seek),
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(dest),
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=VIDEO_FRAME_TIMEOUT, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return None, None
        if (
            proc.returncode == 0
            and dest.is_file()
            and dest.stat().st_size > 0
            and dest.read_bytes()[:2] == JPEG_MAGIC
        ):
            return dest, "ffmpeg-video"
    return None, None


def placeholder_svg(filename: str, reason: str = "") -> bytes:
    """Grey tile that names the frame; shown when no image can be made."""
    name = str(filename or "frame")
    if len(name) > 34:
        name = name[:31] + "..."
    label = xml_escape(name)
    note = xml_escape("no thumbnail" + (f" ({reason})" if reason else ""))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="150" '
        'viewBox="0 0 320 150">'
        '<rect width="320" height="150" fill="#0a0a0a"/>'
        '<rect x="6" y="6" width="308" height="138" rx="6" fill="none" '
        'stroke="#222"/>'
        '<text x="160" y="70" text-anchor="middle" fill="#999" '
        'font-family="ui-monospace,monospace" font-size="13">'
        f"{label}</text>"
        '<text x="160" y="94" text-anchor="middle" fill="#555" '
        f'font-family="ui-monospace,monospace" font-size="10">{note}</text>'
        "</svg>"
    ).encode()


def _log_placeholder(
    source: str,
    relative_path: str,
    reason: str,
    detail: str = "",
    *,
    filename: str | None = None,
    size_bytes: int | None = None,
) -> None:
    cache = thumb_cache_dir()
    try:
        cache.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": source,
            "relative_path": relative_path,
            "filename": filename or Path(relative_path).name,
            "size_bytes": int(size_bytes or 0),
            "reason": reason,
            "detail": detail[:300],
        }
        with (cache / "placeholder-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _key_lock(key: str) -> threading.Lock:
    with _KEYS_LOCK:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _placeholder(
    source: str,
    relative_path: str,
    reason: str,
    detail: str = "",
    *,
    filename: str | None = None,
    size_bytes: int | None = None,
) -> dict[str, Any]:
    name = filename or Path(relative_path).name
    _log_placeholder(
        source,
        relative_path,
        reason,
        detail,
        filename=name,
        size_bytes=size_bytes,
    )
    return {
        "path": None,
        "body": placeholder_svg(name, reason),
        "content_type": "image/svg+xml; charset=utf-8",
        "reason": reason,
        "placeholder": True,
    }


def _cached_name(key: str, edge: int) -> str:
    return f"{key}.jpg" if edge == THUMB_EDGE else f"{key}-{edge}.jpg"


def _make_thumb(
    cfg: UserConfig,
    row: dict[str, Any],
    source_root: str | None,
    cache_dir: Path,
    cache_file: Path,
    edge: int,
) -> dict[str, Any]:
    """Build ``cache_file`` from the source original, or raise OSError."""
    source = str(row["source"])
    rel = str(row["relative_path"])
    filename = str(row.get("filename") or Path(rel).name)
    size_bytes = int(row.get("size_bytes") or 0)
    frame_class = str(row.get("frame_class") or "other")
    if int(row.get("is_stub") or 0):
        return _placeholder(source, rel, "stub", filename=filename, size_bytes=size_bytes)
    if frame_class not in _IMAGE_CLASSES:
        return _placeholder(
            source, rel, "unsupported", f"class={frame_class}", filename=filename, size_bytes=size_bytes
        )
    if not source_root:
        return _placeholder(
            source, rel, "no_source_root", "scan_runs has no root_path", filename=filename, size_bytes=size_bytes
        )

    work = Path(tempfile.mkdtemp(prefix="work-", dir=str(cache_dir)))
    pulled: Path | None = None
    try:
        src = _local_source_file(source_root, rel)
        remote = False
        if src is None and frame_class == "video":
            # Never pull a whole remote video for one frame: splice the
            # head samples and the moov tail into a sparse local stand-in.
            spliced = _spliced_remote_video(cfg, source_root, rel, size_bytes, work)
            if spliced is None:
                return _placeholder(
                    source, rel, "fetch_failed", "remote video range read failed",
                    filename=filename, size_bytes=size_bytes,
                )
            src = spliced
            remote = True
        elif src is None:
            pulled = work / ("pull" + (Path(rel).suffix or ".bin"))
            remote_path = f"{source_root}/{rel}"
            try:
                _remote_fetch(cfg.nas_host, remote_path, pulled)
            except Exception as exc:  # noqa: BLE001 — placeholder, never a 500
                return _placeholder(
                    source, rel, "fetch_failed", str(exc), filename=filename, size_bytes=size_bytes
                )
            src = pulled
            remote = True

        method = "resized"
        tag: str | None = None
        if frame_class == "raw":
            preview, tag = _extract_embedded_preview(cfg, src, work)
            if preview is None:
                return _placeholder(
                    source, rel, "no_preview", "no PreviewImage/JpgFromRaw", filename=filename, size_bytes=size_bytes
                )
            method = "embedded-preview"
        elif frame_class == "video":
            frame, tag = _ffmpeg_video_frame(cfg, src, work)
            if frame is None:
                return _placeholder(
                    source, rel, "no_preview", "ffmpeg could not extract a video frame",
                    filename=filename, size_bytes=size_bytes,
                )
            preview = frame
            method = "ffmpeg-video"
        elif frame_class == "heic":
            decoded, tag = _ffmpeg_decode(cfg, src, work)
            if decoded is not None:
                preview = decoded
                method = "ffmpeg-heic"
            else:
                preview = src
        else:
            preview = src

        dims = proof.jpeg_dimensions(preview) if method in ("embedded-preview", "ffmpeg-heic", "ffmpeg-video") or frame_class == "jpeg" else None
        width = int(dims[0]) if dims else None
        height = int(dims[1]) if dims else None
        if dims and max(dims) < MIN_SOURCE_EDGE:
            return _placeholder(
                source, rel, "too_small", f"{dims[0]}x{dims[1]}", filename=filename, size_bytes=size_bytes
            )

        out = work / "out.jpg"
        if not _resize_jpeg(cfg, preview, out, edge):
            reason = "no_resizer" if _resize_tool(cfg)[0] is None else "resize_failed"
            return _placeholder(
                source, rel, reason, f"edge={edge}", filename=filename, size_bytes=size_bytes
            )
        if not out.is_file() or out.stat().st_size == 0 or out.read_bytes()[:2] != JPEG_MAGIC:
            return _placeholder(
                source, rel, "resize_failed", "not a JPEG", filename=filename, size_bytes=size_bytes
            )
        if out.stat().st_size > 4 * max_bytes_for(edge):
            return _placeholder(
                source, rel, "too_big", f"{out.stat().st_size} bytes", filename=filename, size_bytes=size_bytes
            )

        os.replace(out, cache_file)
        meta = {
            "source": source,
            "relative_path": rel,
            "size_bytes": size_bytes,
            "edge": edge,
            "width": width,
            "height": height,
            "method": method,
            "tag": tag,
            "bytes": cache_file.stat().st_size,
            "fetched_remote": remote,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        cache_file.with_suffix(".json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        return {
            "path": cache_file,
            "body": cache_file.read_bytes(),
            "content_type": "image/jpeg",
            "reason": None,
            "placeholder": False,
        }
    finally:
        if pulled is not None:
            try:
                pulled.unlink()
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


def thumb_for(
    cfg: UserConfig,
    source: str,
    relative_path: str,
    *,
    edge: int = THUMB_EDGE,
) -> dict[str, Any]:
    """Thumbnail for one catalog row.

    Raises ThumbRequestError for a bad path or unknown row.  Every other
    failure turns into a placeholder tile.
    """
    try:
        edge = int(edge)
    except (TypeError, ValueError) as exc:
        raise ThumbRequestError("edge must be an integer") from exc
    if edge < 64 or edge > MAX_EDGE:
        raise ThumbRequestError(f"edge must be between 64 and {MAX_EDGE}")
    source = str(source or "")
    row, source_root = _row_and_root(cfg, source, relative_path)
    rel = str(row["relative_path"])
    key = thumb_key(source, rel, row.get("size_bytes"))
    name = _cached_name(key, edge)
    cache_dir = thumb_cache_dir()
    cache_file = cache_dir / name

    if cache_file.is_file() and cache_file.stat().st_size > 0:
        try:
            body = cache_file.read_bytes()
        except OSError:
            body = b""
        if body.startswith(JPEG_MAGIC):
            return {
                "path": cache_file,
                "body": body,
                "content_type": "image/jpeg",
                "reason": None,
                "placeholder": False,
            }

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _placeholder(
            source,
            rel,
            "cache_failed",
            str(exc),
            filename=row.get("filename"),
            size_bytes=row.get("size_bytes"),
        )

    lock = _key_lock(name)
    with lock:
        if cache_file.is_file() and cache_file.stat().st_size > 0:
            try:
                body = cache_file.read_bytes()
            except OSError:
                body = b""
            if body.startswith(JPEG_MAGIC):
                return {
                    "path": cache_file,
                    "body": body,
                    "content_type": "image/jpeg",
                    "reason": None,
                    "placeholder": False,
                }
        try:
            return _make_thumb(cfg, row, source_root, cache_dir, cache_file, edge)
        except Exception as exc:  # noqa: BLE001 — placeholder, never a 500
            return _placeholder(
                source,
                rel,
                "error",
                f"{type(exc).__name__}: {exc}",
                filename=row.get("filename"),
                size_bytes=row.get("size_bytes"),
            )


_VIDEO_CONTENT_TYPES = {
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
    ".3gp": "video/3gpp",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


def video_url(source: str, relative_path: str) -> str:
    query = urlencode({"source": source, "path": relative_path})
    return "/api/video?" + query


def video_playback(cfg: UserConfig, source: str, relative_path: str) -> dict[str, Any]:
    """Resolve a catalog video row for streaming playback.

    Raises ThumbRequestError for a bad path, an unknown row, or a row that
    is not a video.  The caller serves ``local_path`` when set, otherwise
    range-reads ``remote_path`` on ``cfg.nas_host``.
    """
    source = str(source or "")
    row, source_root = _row_and_root(cfg, source, relative_path)
    rel = str(row["relative_path"])
    if str(row.get("frame_class") or "") != "video":
        raise ThumbRequestError("path is not a video row")
    if int(row.get("is_stub") or 0):
        raise ThumbRequestError("video row is a stub")
    local_path = _local_source_file(source_root, rel) if source_root else None
    if local_path is not None:
        size = local_path.stat().st_size
    else:
        size = int(row.get("size_bytes") or 0)
    content_type = (
        _VIDEO_CONTENT_TYPES.get(Path(rel).suffix.lower())
        or mimetypes.guess_type(rel)[0]
        or "application/octet-stream"
    )
    return {
        "row": row,
        "source_root": source_root,
        "local_path": local_path,
        "remote_path": f"{source_root}/{rel}" if source_root else None,
        "size": size,
        "content_type": content_type,
    }
