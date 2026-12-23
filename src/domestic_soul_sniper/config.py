"""User config and first-run setup."""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .paths import (
    CONFIG_DIR,
    CONFIG_PATH,
    DEFAULT_ARCHIVE,
    DEFAULT_CATALOG,
    DEFAULT_DUPES_REMOTE_ROOT,
    DEFAULT_PROXY_ROOT,
    DEFAULT_SNAPSHOT_REMOTE_ROOT,
    DEFAULT_SNAPSHOTS,
    DEFAULT_SYNC_REMOTE_ROOT,
)


@dataclass
class UserConfig:
    creator: str = ""
    copyright: str = ""
    contact: str = ""
    archive_root: str = str(DEFAULT_ARCHIVE)
    default_stock: str = "acros"
    # Color look paired with the mono stock for new sessions (GSD-308):
    # pro-neg-hi | astia | velvia | "" (no color variant).
    color_stock: str = "pro-neg-hi"
    tools: dict[str, str] = field(default_factory=dict)
    catalog_path: str = str(DEFAULT_CATALOG)
    proxy_root: str = str(DEFAULT_PROXY_ROOT)
    nas_host: str = "lewinarchives"
    nas_python: str = "python3"
    snapshot_dir: str = str(DEFAULT_SNAPSHOTS)
    snapshot_remote_root: str = DEFAULT_SNAPSHOT_REMOTE_ROOT
    sync_remote_root: str = DEFAULT_SYNC_REMOTE_ROOT
    dupes_remote_root: str = DEFAULT_DUPES_REMOTE_ROOT
    # GSD-306: days a reject stays recoverable before it may be purged.
    # A session can override it with its own cooling_off_days field.
    cooling_off_days: int = 30
    # Kept RAWs live outside the Plex photo folders (GSD-304). Empty -> default.
    kept_raw_root: str = ""
    # Canonical NAS tree for import-time RAW backups (GSD-311):
    # <nas_archive_root>/YYYY/YYYY-MM-DD-slug/raw/.  Empty -> sync_remote_root.
    nas_archive_root: str = ""
    # Local stand-in folder for that tree (tests / offline rehearsal).  When
    # set, backups and eviction checks use it instead of SSH to nas_host.
    nas_archive_local_root: str = ""
    # Push imported RAW copies to the NAS at the end of import (two-copy rule).
    raw_backup_enabled: bool = True
    sessionize_gap_minutes: float = 90.0
    # GSD-88: sharpness score under which the library shows "looks soft".
    # A starting guess for JD to tune; ImageMagick/ffmpeg scores are hints.
    sharpness_soft_threshold: float = 100.0

    def archive_path(self) -> Path:
        return Path(self.archive_root).expanduser().resolve()


def _which(name: str) -> str | None:
    return shutil.which(name)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _as_days(value: Any, default: int) -> int:
    """Whole days, never negative; missing or junk falls back to default."""
    if value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def detect_tools() -> dict[str, str]:
    found: dict[str, str] = {}
    for name in ("rawtherapee-cli", "exiftool", "magick", "convert"):
        path = _which(name)
        if path:
            found[name] = path
    return found


def _as_float(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def load_config(path: Path = CONFIG_PATH) -> UserConfig | None:
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    tools = data.get("tools") or {}
    return UserConfig(
        creator=str(data.get("creator") or ""),
        copyright=str(data.get("copyright") or ""),
        contact=str(data.get("contact") or ""),
        archive_root=str(data.get("archive_root") or DEFAULT_ARCHIVE),
        default_stock=str(data.get("default_stock") or "acros"),
        color_stock=(
            "pro-neg-hi"
            if data.get("color_stock") is None
            else str(data.get("color_stock"))
        ),
        tools=dict(tools),
        catalog_path=str(data.get("catalog_path") or DEFAULT_CATALOG),
        proxy_root=str(data.get("proxy_root") or DEFAULT_PROXY_ROOT),
        nas_host=str(data.get("nas_host") or "lewinarchives"),
        nas_python=str(data.get("nas_python") or "python3"),
        snapshot_dir=str(data.get("snapshot_dir") or DEFAULT_SNAPSHOTS),
        snapshot_remote_root=str(
            data.get("snapshot_remote_root") or DEFAULT_SNAPSHOT_REMOTE_ROOT
        ),
        sync_remote_root=str(data.get("sync_remote_root") or DEFAULT_SYNC_REMOTE_ROOT),
        dupes_remote_root=str(
            data.get("dupes_remote_root") or DEFAULT_DUPES_REMOTE_ROOT
        ),
        cooling_off_days=_as_days(data.get("cooling_off_days"), 30),
        kept_raw_root=str(data.get("kept_raw_root") or ""),
        nas_archive_root=str(data.get("nas_archive_root") or ""),
        nas_archive_local_root=str(data.get("nas_archive_local_root") or ""),
        raw_backup_enabled=_as_bool(data.get("raw_backup_enabled"), True),
        sessionize_gap_minutes=float(data.get("sessionize_gap_minutes") or 90.0),
        sharpness_soft_threshold=_as_float(data.get("sharpness_soft_threshold"), 100.0),
    )


def save_config(cfg: UserConfig, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = asdict(cfg)
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{label}{suffix}: ").strip()
    except EOFError:
        value = ""
    return value or default


def run_setup(force: bool = False) -> UserConfig:
    """Interactive setup; writes config.yaml."""
    existing = load_config()
    if existing and not force:
        print(f"Config already exists: {CONFIG_PATH}")
        print("Re-run with intent to overwrite via photo setup --force")
        tools = detect_tools()
        existing.tools = tools
        save_config(existing)
        _print_tools(tools)
        return existing

    print("domestic-soul-sniper setup")
    print("Identity metadata (applied on meta/export). Leave blank to skip.")
    base = existing or UserConfig()
    creator = _prompt("Creator / by-line", base.creator)
    copyright_ = _prompt(
        "Copyright notice", base.copyright or _default_copyright(creator)
    )
    contact = _prompt("Contact (email/url, optional)", base.contact)
    archive = _prompt("Archive root", base.archive_root or str(DEFAULT_ARCHIVE))

    tools = detect_tools()
    cfg = UserConfig(
        creator=creator,
        copyright=copyright_,
        contact=contact,
        archive_root=str(Path(archive).expanduser()),
        default_stock="acros",
        color_stock=base.color_stock,
        tools=tools,
        catalog_path=base.catalog_path or str(DEFAULT_CATALOG),
        proxy_root=base.proxy_root or str(DEFAULT_PROXY_ROOT),
        nas_host=base.nas_host,
        nas_python=base.nas_python,
        snapshot_dir=base.snapshot_dir,
        snapshot_remote_root=base.snapshot_remote_root,
        sync_remote_root=base.sync_remote_root,
        dupes_remote_root=base.dupes_remote_root,
        cooling_off_days=base.cooling_off_days,
        kept_raw_root=base.kept_raw_root,
        nas_archive_root=base.nas_archive_root,
        nas_archive_local_root=base.nas_archive_local_root,
        raw_backup_enabled=base.raw_backup_enabled,
        sessionize_gap_minutes=base.sessionize_gap_minutes,
        sharpness_soft_threshold=base.sharpness_soft_threshold,
    )
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfg.archive_path().mkdir(parents=True, exist_ok=True)
    save_config(cfg)
    print(f"Wrote {CONFIG_PATH}")
    _print_tools(tools)
    if "rawtherapee-cli" not in tools:
        print("WARNING: rawtherapee-cli not found on PATH")
    if "exiftool" not in tools:
        print("WARNING: exiftool not found on PATH")
    return cfg


def _default_copyright(creator: str) -> str:
    if not creator:
        return ""
    from datetime import date

    return f"© {date.today().year} {creator}. All rights reserved."


def _print_tools(tools: dict[str, str]) -> None:
    print("Tools:")
    for name in ("rawtherapee-cli", "exiftool", "magick", "convert"):
        print(f"  {name}: {tools.get(name, 'NOT FOUND')}")


def require_config() -> UserConfig:
    cfg = load_config()
    if cfg is None:
        print("No config found — running first-time setup.")
        cfg = run_setup(force=True)
    else:
        # refresh tool paths
        tools = detect_tools()
        if tools != cfg.tools:
            cfg.tools = tools
            save_config(cfg)
    return cfg
