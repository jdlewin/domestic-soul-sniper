"""Resolve package and recipe paths."""

from __future__ import annotations

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent.parent
RECIPES_DIR = REPO_ROOT / "recipes"
RT_RECIPES = RECIPES_DIR / "rawtherapee"
EXPORT_RECIPES = RECIPES_DIR / "exports"

CONFIG_DIR = Path.home() / ".config" / "domestic-soul-sniper"
CONFIG_PATH = CONFIG_DIR / "config.yaml"

DEFAULT_ARCHIVE = Path.home() / "Pictures" / "archive"
DEFAULT_CATALOG = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "catalog.db"
)
DEFAULT_PROXY_ROOT = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "proxies"
)
DEFAULT_SNAPSHOTS = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "snapshots"
)
DEFAULT_SESSIONIZE_WORK = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "sessionize-previews"
)
DEFAULT_WATCH_STATE_DIR = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "cards"
)
DEFAULT_SNAPSHOT_REMOTE_ROOT = "/volume1/Photo Archive/domestic-soul-sniper/catalog"
# Kept RAWs live in their own tree outside the Plex photo folders (GSD-304).
# Default sits in the epic's control folder on the NAS.
DEFAULT_KEPT_RAW_REMOTE_ROOT = "/volume1/Photo Archive/domestic-soul-sniper/kept-raws"
DEFAULT_SYNC_REMOTE_ROOT = "/volume1/Photo Archive/domestic-soul-sniper/sessions"
DEFAULT_DUPES_REMOTE_ROOT = "/volume1/Photo Archive/domestic-soul-sniper/dupes"
# GSD-345: one deletion manifest per folder-month, reviewed before any delete.
DEFAULT_RECLAIM_MANIFESTS = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "reclaim-manifests"
)
# GSD-345: key that signs an owner approval.  Kept outside the manifest folder
# so a hand-edited manifest cannot forge a sign-off.
DEFAULT_RECLAIM_APPROVAL_KEY = (
    Path.home() / ".local" / "share" / "domestic-soul-sniper" / "reclaim-approval.key"
)


def recipe_pp3(name: str) -> Path:
    path = RT_RECIPES / f"{name}.pp3"
    if not path.is_file():
        raise FileNotFoundError(f"Missing PP3 recipe: {path}")
    return path


def export_recipe(name: str = "default") -> Path:
    path = EXPORT_RECIPES / f"{name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"Missing export recipe: {path}")
    return path
