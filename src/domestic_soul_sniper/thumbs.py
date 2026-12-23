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
  JpgFromRaw), JPG/PNG/TIFF originals are resized directly.  Non-images and
  videos get a placeholder tile.
* Anything that cannot make a thumbnail yields a placeholder SVG tile with
  the filename, logged to ``placeholder-log.jsonl``.  A bad request (unknown
  row, traversal path) is a ThumbRequestError, which the web layer maps to
  400.  Never a 500 and never a broken image.
"""

from __future__ import annotations

import hashlib
import json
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
LARGE_EDGE = 1024
MAX_EDGE = 1024
MIN_SOURCE_EDGE = 160
MAX_BYTES = 200 * 1024
RESIZE_QUALITIES = (80, 70, 60, 45)
REMOTE_TIMEOUT = 45.0
RESIZE_TIMEOUT = 30.0
SSH_CONNECT_TIMEOUT = 10
JPEG_MAGIC = b"\xff\xd8"

_IMAGE_CLASSES = {"jpeg", "raw", "tiff", "png", "heic", "image"}
_KEYS_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


class ThumbRequestError(ValueError):
    """The request is not a usable catalog row (web layer answers 400)."""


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
            "ORDER BY started_at DESC, id DESC LIMIT 1",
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
            if dest.stat().st_size <= MAX_BYTES:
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
    if frame_class == "video":
        return _placeholder(source, rel, "video", filename=filename, size_bytes=size_bytes)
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
        if src is None:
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
        elif frame_class == "heic":
            decoded, tag = _ffmpeg_decode(cfg, src, work)
            if decoded is not None:
                preview = decoded
                method = "ffmpeg-heic"
            else:
                preview = src
        else:
            preview = src

        dims = proof.jpeg_dimensions(preview) if method in ("embedded-preview", "ffmpeg-heic") or frame_class == "jpeg" else None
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
        if out.stat().st_size > MAX_BYTES:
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
