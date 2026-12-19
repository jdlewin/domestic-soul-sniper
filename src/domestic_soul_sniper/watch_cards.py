"""GSD-310: open the pre-scanned sessionizer when a card is inserted.

The watcher is read-only on the card. It checks that the mounted volume has
still-image files (RAF/CR2/NEF/JPG), makes one launch key from the volume id
plus the mount path, ignores repeat events while that card stays mounted,
starts ``photo web`` if nothing is listening, and opens the GSD-300 sessionize
page for the mount. Nothing is copied or imported: the human confirms the
ranges on that page.

State and logs live under ``~/.local/share/domestic-soul-sniper/cards`` — never
on the card or any source folder.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from . import sessionize
from .paths import DEFAULT_WATCH_STATE_DIR

DEFAULT_PORT = 8000
#: Folders a mount root scan ignores (OS bookkeeping, not camera cards).
_SKIP_DIRS = frozenset({
    ".Spotlight-V100",
    ".fseventsd",
    ".Trashes",
    "System Volume Information",
    "$RECYCLE.BIN",
})


def default_state_dir() -> Path:
    return DEFAULT_WATCH_STATE_DIR


def state_file(state_dir: Path | None = None) -> Path:
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    return base / "watched.json"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _darwin_bsd_name(mount: Path) -> str | None:
    """BSD device name (e.g. disk4s1) for a mounted path, from `mount`."""
    try:
        cp = subprocess.run(
            ["mount"], capture_output=True, text=True, timeout=2, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    target = str(mount)
    for line in cp.stdout.splitlines():
        match = re.match(r"^(/dev/\S+) on (.+) \(", line)
        if not match:
            continue
        mount_point = match.group(2).replace("\\040", " ")
        if mount_point == target:
            return match.group(1).rsplit("/", 1)[-1]
    return None


def _darwin_disk_info(mount: Path) -> dict:
    """Volume UUID, internal flag and removable flag from DiskArbitration.

    A direct DiskArbitration call is instant; ``diskutil info`` can take 10+
    seconds on a freshly attached card. Never raises; returns {} on failure.
    """
    bsd = _darwin_bsd_name(mount)
    if not bsd:
        return {}
    try:
        import ctypes
        from ctypes import c_bool, c_char_p, c_long, c_uint32, c_ulong, c_void_p

        cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        da = ctypes.CDLL(
            "/System/Library/Frameworks/DiskArbitration.framework/DiskArbitration"
        )
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
        cf.CFStringGetCString.restype = c_bool
        cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        cf.CFDictionaryGetValue.restype = c_void_p
        cf.CFGetTypeID.argtypes = [c_void_p]
        cf.CFGetTypeID.restype = c_ulong
        cf.CFStringGetTypeID.restype = c_ulong
        cf.CFBooleanGetTypeID.restype = c_ulong
        cf.CFBooleanGetValue.argtypes = [c_void_p]
        cf.CFBooleanGetValue.restype = c_bool
        cf.CFUUIDGetTypeID.restype = c_ulong
        cf.CFUUIDCreateString.argtypes = [c_void_p, c_void_p]
        cf.CFUUIDCreateString.restype = c_void_p
        cf.CFRelease.argtypes = [c_void_p]
        cf.CFRelease.restype = None
        da.DASessionCreate.argtypes = [c_void_p]
        da.DASessionCreate.restype = c_void_p
        da.DADiskCreateFromBSDName.argtypes = [c_void_p, c_void_p, c_char_p]
        da.DADiskCreateFromBSDName.restype = c_void_p
        da.DADiskCopyDescription.argtypes = [c_void_p]
        da.DADiskCopyDescription.restype = c_void_p

        session = da.DASessionCreate(None)
        disk = da.DADiskCreateFromBSDName(None, session, bsd.encode()) if session else None
        if not disk:
            return {}
        desc = da.DADiskCopyDescription(disk)
        if not desc:
            return {}

        utf8 = 0x08000100
        string_tid = cf.CFStringGetTypeID()
        bool_tid = cf.CFBooleanGetTypeID()
        uuid_tid = cf.CFUUIDGetTypeID()

        def cf_string(ref: int) -> str | None:
            buf = ctypes.create_string_buffer(512)
            if cf.CFStringGetCString(ref, buf, 512, utf8):
                return buf.value.decode("utf-8", "replace")
            return None

        out: dict = {}
        for name in (
            "DAVolumeUUID",
            "DAMediaUUID",
            "DADeviceInternal",
            "DAMediaRemovable",
        ):
            key = cf.CFStringCreateWithCString(None, name.encode(), utf8)
            if not key:
                continue
            value = cf.CFDictionaryGetValue(desc, key)
            cf.CFRelease(key)
            if not value:
                continue
            type_id = cf.CFGetTypeID(value)
            if type_id == string_tid:
                text = cf_string(value)
                if text:
                    out[name] = text
            elif type_id == bool_tid:
                out[name] = bool(cf.CFBooleanGetValue(value))
            elif type_id == uuid_tid:
                text_ref = cf.CFUUIDCreateString(None, value)
                if text_ref:
                    text = cf_string(text_ref)
                    cf.CFRelease(text_ref)
                    if text:
                        out[name] = text
        return out
    except Exception:  # noqa: BLE001 - optional macOS fast path, never fatal
        return {}


def volume_id(mount: Path) -> str:
    """Stable id for the mounted volume: filesystem UUID, else device number.

    macOS uses DiskArbitration (fast); Linux uses findmnt/blkid. Never raises;
    falls back to ``dev:<st_dev>`` for fake dirs and unusual filesystems.
    """
    mount = Path(mount)
    try:
        stat = mount.stat()
    except OSError:
        return "missing"
    fallback = f"dev:{stat.st_dev}"
    if sys.platform == "darwin":
        info = _darwin_disk_info(mount)
        for key in ("DAVolumeUUID", "DAMediaUUID"):
            value = info.get(key)
            if isinstance(value, str) and value:
                return value
        return fallback
    try:
        if shutil.which("findmnt"):
            cp = subprocess.run(
                ["findmnt", "-n", "-o", "UUID", "--target", str(mount)],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if cp.returncode == 0 and cp.stdout.strip():
                return cp.stdout.strip().splitlines()[0].strip()
            if shutil.which("blkid"):
                src = subprocess.run(
                    ["findmnt", "-n", "-o", "SOURCE", "--target", str(mount)],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    check=False,
                )
                if src.returncode == 0 and src.stdout.strip():
                    uuid = subprocess.run(
                        ["blkid", "-s", "UUID", "-o", "value", src.stdout.strip()],
                        capture_output=True,
                        text=True,
                        timeout=4,
                        check=False,
                    )
                    if uuid.returncode == 0 and uuid.stdout.strip():
                        return uuid.stdout.strip().splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return fallback


def mount_key(volume: str, mount: Path) -> str:
    """One card insertion identity: volume id + mount path."""
    return f"{volume}:{mount}"


def find_first_image(mount: Path) -> Path | None:
    """First still-image file under mount, or None. Read-only name walk."""
    suffixes = set(sessionize.STILL_FORMATS)
    stack = [Path(mount)]
    while stack:
        folder = stack.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _SKIP_DIRS:
                        subdirs.append(Path(entry.path))
                elif (
                    entry.is_file(follow_symlinks=False)
                    and Path(entry.name).suffix.lower() in suffixes
                ):
                    return Path(entry.path)
            except OSError:
                continue
        stack.extend(reversed(subdirs))
    return None


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "active": {}}
    if not isinstance(data, dict) or not isinstance(data.get("active"), dict):
        return {"version": 1, "active": {}}
    return data


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    tmp.replace(path)


def _prune_state(state: dict) -> bool:
    """Drop entries whose mount is gone or now holds a different volume."""
    active = state.setdefault("active", {})
    changed = False
    for key, entry in list(active.items()):
        mount_raw = entry.get("mount") if isinstance(entry, dict) else None
        if not mount_raw:
            del active[key]
            changed = True
            continue
        mount = Path(str(mount_raw))
        if not mount.is_dir():
            del active[key]
            changed = True
            continue
        stored = str(entry.get("volume_id") or "")
        if stored and volume_id(mount) != stored:
            del active[key]
            changed = True
    return changed


def prune_state(state_dir: Path | None = None) -> dict:
    path = state_file(state_dir)
    state = _load_state(path)
    if _prune_state(state):
        _save_state(path, state)
    return state


def sessionize_url(mount: Path, port: int = DEFAULT_PORT) -> str:
    query = urllib.parse.urlencode({"path": str(mount)})
    return f"http://127.0.0.1:{int(port)}/sessionize?{query}"


def server_is_up(port: int = DEFAULT_PORT, timeout: float = 0.75) -> bool:
    url = f"http://127.0.0.1:{int(port)}/sessionize"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read()
            return resp.status == 200 and b"/api/sessionize" in body
    except (urllib.error.URLError, OSError, ValueError):
        return False


def web_command(port: int = DEFAULT_PORT, python: str | None = None) -> list[str]:
    return [
        python or sys.executable,
        "-m",
        "domestic_soul_sniper.cli",
        "web",
        "--port",
        str(int(port)),
    ]


def spawn_web_server(port: int, state_dir: Path | None = None) -> None:
    """Start ``photo web`` detached and log it in the watcher state folder."""
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    base.mkdir(parents=True, exist_ok=True)
    log = base / "web.log"
    with open(log, "ab") as out:
        subprocess.Popen(
            web_command(port),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def wait_for_server(
    port: int = DEFAULT_PORT, timeout: float = 5.0, interval: float = 0.1
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if server_is_up(port):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def open_url(url: str) -> bool:
    if sys.platform == "darwin":
        argv = ["open", url]
    else:
        argv = ["xdg-open", url]
    if not shutil.which(argv[0]):
        return False
    try:
        cp = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return cp.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def fallback_command(url: str, port: int, *, server_running: bool) -> str:
    """One-line exact command to open the sessionizer by hand."""
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    quoted = shlex.quote(url)
    if server_running:
        return f"{opener} {quoted}"
    return f"photo web --port {int(port)} & {opener} {quoted}"


def watch_cards(
    mount: Path,
    *,
    port: int = DEFAULT_PORT,
    state_dir: Path | None = None,
    open_browser: bool = True,
    ensure_server: bool = True,
    opener: Callable[[str], bool] | None = None,
    server_wait_seconds: float = 5.0,
) -> dict:
    """Handle one mount event for ``mount``. Never raises for bad volumes.

    Returns a dict with ``status``: ``noop`` (not a folder or no images),
    ``duplicate`` (already launched while mounted), or ``launched``.
    """
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    path = state_file(base)
    mount_arg = Path(mount).expanduser()
    result: dict = {
        "mount": str(mount_arg),
        "status": "noop",
        "reason": "",
        "url": "",
        "key": "",
        "volume_id": "",
        "server_started": False,
        "browser_opened": False,
        "message": "",
        "command": "",
    }
    if not mount_arg.is_dir():
        result["reason"] = "not a directory"
        return result
    mount_resolved = mount_arg.resolve()
    result["mount"] = str(mount_resolved)

    state = _load_state(path)
    pruned = _prune_state(state)
    vol = volume_id(mount_resolved)
    key = mount_key(vol, mount_resolved)
    result["volume_id"] = vol
    result["key"] = key

    if key in state["active"]:
        if pruned:
            _save_state(path, state)
        result["status"] = "duplicate"
        result["reason"] = "already launched for this insertion"
        result["url"] = str(state["active"][key].get("url") or "")
        return result

    if find_first_image(mount_resolved) is None:
        if pruned:
            _save_state(path, state)
        result["reason"] = "no image files"
        return result

    url = sessionize_url(mount_resolved, port)
    result["url"] = url

    server_up = server_is_up(port)
    server_started = False
    if not server_up and ensure_server:
        try:
            spawn_web_server(port, base)
        except OSError as e:
            result["reason"] = f"could not start photo web: {e}"
        else:
            if wait_for_server(port, timeout=server_wait_seconds):
                server_up = True
                server_started = True
    result["server_started"] = server_started

    state["active"][key] = {
        "mount": str(mount_resolved),
        "volume_id": vol,
        "url": url,
        "launched_at": _now(),
        "server_started": server_started,
    }
    _save_state(path, state)
    result["status"] = "launched"

    opened = False
    if open_browser:
        open_fn = opener or open_url
        try:
            opened = bool(open_fn(url))
        except Exception:  # noqa: BLE001 - a broken opener must not stop the launch
            opened = False
    result["browser_opened"] = opened

    if server_up and opened:
        result["message"] = f"opened {url}"
    elif server_up:
        cmd = fallback_command(url, port, server_running=True)
        result["command"] = cmd
        result["message"] = f"open the sessionizer: {cmd}"
    else:
        cmd = fallback_command(url, port, server_running=False)
        result["command"] = cmd
        result["message"] = f"sessionizer web is not running; open it: {cmd}"
    return result


def default_watch_roots() -> list[Path]:
    user = Path.home().name
    if sys.platform == "darwin":
        return [Path("/Volumes")]
    return [
        Path("/run/media") / user,
        Path("/media") / user,
        Path("/mnt"),
    ]


def is_internal_volume(mount: Path) -> bool:
    """True for an internal disk (skip Macintosh HD while polling /Volumes)."""
    if sys.platform != "darwin":
        return False
    return _darwin_disk_info(mount).get("DADeviceInternal") is True


def watch_roots(
    *,
    roots: list[Path] | None = None,
    port: int = DEFAULT_PORT,
    state_dir: Path | None = None,
    poll_seconds: float = 2.0,
    open_browser: bool = True,
    opener: Callable[[str], bool] | None = None,
    max_polls: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_event: Callable[[dict], None] | None = None,
    server_wait_seconds: float = 5.0,
    launch_existing: bool = False,
) -> list[dict]:
    """Poll mount roots and launch once per newly inserted card.

    Volumes already present at start are baselined and not launched unless
    ``launch_existing`` is true. ``max_polls`` is for tests; production leaves
    it None.
    """
    root_list = [Path(r) for r in (roots if roots is not None else default_watch_roots())]
    handled: set[Path] = set()
    attempts: dict[Path, int] = {}
    previous: set[Path] = set()
    events: list[dict] = []
    polls = 0
    first = True
    while max_polls is None or polls < max_polls:
        polls += 1
        current: set[Path] = set()
        for root in root_list:
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir())
            except OSError:
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                try:
                    if child.is_dir():
                        current.add(child)
                except OSError:
                    continue
        if first and not launch_existing:
            handled = set(current)
            previous = set(current)
            first = False
            if max_polls is not None and polls >= max_polls:
                break
            sleep(poll_seconds)
            continue
        first = False
        handled &= current
        for gone in [m for m in attempts if m not in current]:
            del attempts[gone]
        if previous - current:
            prune_state(state_dir)
        for mount in sorted(current - handled):
            if mount.resolve() == Path("/") or is_internal_volume(mount):
                handled.add(mount)
                continue
            attempts[mount] = attempts.get(mount, 0) + 1
            res = watch_cards(
                mount,
                port=port,
                state_dir=state_dir,
                open_browser=open_browser,
                opener=opener,
                server_wait_seconds=server_wait_seconds,
            )
            status = res.get("status")
            if status in ("launched", "duplicate"):
                handled.add(mount)
                attempts.pop(mount, None)
                events.append(res)
                if on_event and res.get("message"):
                    on_event(res)
            elif res.get("reason") == "no image files" and attempts[mount] >= 3:
                # Empty volumes retry briefly (a fresh mount can show an empty
                # folder for a moment), then go quiet until unplugged.
                handled.add(mount)
                attempts.pop(mount, None)
        previous = current
        if max_polls is not None and polls >= max_polls:
            break
        sleep(poll_seconds)
    return events
