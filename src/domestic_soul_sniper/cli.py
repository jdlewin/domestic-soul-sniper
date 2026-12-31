"""photo CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from . import __version__
from .catalog import (
    apply_frame_correction,
    apply_uniform_offset,
    catalog_files,
    catalog_months,
    catalog_months_by_date,
    catalog_stats,
    catalog_status,
    folder_report,
    format_correction_human,
    format_files_human,
    format_months_by_date_human,
    format_months_human,
    format_report_human,
    format_stats_human,
    format_status_human,
    format_strip_human,
    init_catalog,
    months_to_csv,
    neighbor_strip,
)
from .catalog import to_json as catalog_to_json
from .config import UserConfig, load_config, require_config, run_setup
from .dupes import (
    HASH_BATCH_SIZE,
    HASH_SSH_TIMEOUT,
    duplicate_report,
    find_candidates,
    format_candidates_human,
    format_dupes_report_human,
    format_hash_human,
    hash_candidates,
    push_report,
)
from .export import run_export
from .grade import run_grade
from .home import build_on_this_day_home, format_home_human
from .import_card import import_photos
from .meta import run_meta
from .proof import run_proof
from .purge import (
    PURGE_CONFIRM,
    format_hygiene_human,
    format_purge_human,
    hygiene,
    purge_rejected_masters,
)
from .reclaim import RECLAIM_CONFIRM
from .remote_scan import format_scan_remote_human, scan_remote
from .scanner import format_scan_human, scan_local
from .scoreboard import ScoreboardError, resolve_history_path, write_report
from .session import load_session, save_session
from .shards import (
    format_shards_human,
    pull_shards_local,
    pull_shards_remote,
    push_chunks_local,
    push_chunks_remote,
    rebuild_from_store_local,
    shard_status_local,
    shard_status_remote,
)
from .sharpness import (
    SharpnessError,
    format_score_summary,
    score_catalog,
)
from .snapshot import (
    create_snapshot,
    default_remote_root,
    default_snapshot_dir,
    format_restore_human,
    format_snapshot_human,
    new_snapshot_id,
    pull_snapshot_local,
    pull_snapshot_remote,
    push_snapshot_local,
    push_snapshot_remote,
    resolve_host,
    restore_snapshot,
)
from .status import build_status, format_human, to_json
from .sync import format_sync_human, local_session_for, sync_session


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="photo",
        description="domestic-soul-sniper — X-E3 ACROS photography pipeline",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    setup = sub.add_parser("setup", help="Create or update user config (interactive)")
    setup.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing identity fields via prompts",
    )

    imp = sub.add_parser("import", help="Import RAF from card or folder into a session")
    imp.add_argument("path", type=Path, help="Card mount or folder of RAF files")
    imp.add_argument("--name", dest="name", default=None, help="Session slug")
    imp.add_argument(
        "--date",
        type=_parse_date,
        default=None,
        help="Session date YYYY-MM-DD (default: from first RAF)",
    )
    imp.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Import at most N RAF files (smoke/dev)",
    )
    imp.add_argument(
        "--correct-dt",
        default=None,
        help="Correct capture datetime for FIRST image 'YYYY-MM-DD HH:MM[:SS]' (applies delta to all)",
    )
    imp.add_argument(
        "--gps",
        default=None,
        help="Shoot location LAT,LON or Google Maps link (stored on session for meta)",
    )
    imp.add_argument(
        "--color-stock",
        dest="color_stock",
        default=None,
        help=(
            "Color variant stock: pro-neg-hi|astia|velvia, or none for a "
            "single-stock session (default: config color_stock, pro-neg-hi)"
        ),
    )
    imp.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive date/time confirmation prompt",
    )

    proof = sub.add_parser("proof", help="Write fast proof JPEGs (embedded previews)")
    proof.add_argument("session", type=Path, help="Session directory")
    proof.add_argument(
        "--selects-only",
        action="store_true",
        help="Only proof frames listed in selects/ (default: all raws)",
    )
    proof.add_argument(
        "--no-rt-fallback",
        action="store_true",
        help="Skip RawTherapee fallback for frames without embedded previews",
    )

    grade = sub.add_parser("grade", help="Grade with film stock (default: acros)")
    grade.add_argument("session", type=Path, help="Session directory")
    grade.add_argument(
        "--stock",
        default=None,
        help="Stock id (default: acros)",
    )
    grade.add_argument(
        "--color-stock",
        dest="color_stock",
        default=None,
        help=(
            "Color variant stock: pro-neg-hi|astia|velvia, or none for a "
            "single-stock legacy layout (default: session color_stock)"
        ),
    )

    meta = sub.add_parser("meta", help="Apply metadata to graded files (or raws)")
    meta.add_argument("session", type=Path, help="Session directory")
    meta.add_argument(
        "--keyword",
        action="append",
        default=[],
        dest="keywords",
        help="Keyword (repeatable)",
    )
    meta.add_argument("--gps", default=None, help="LAT,LON or Google Maps link")
    meta.add_argument(
        "--time-shift",
        default=None,
        help="Shift capture dates, e.g. +2h, -90m, +1:30 (camera clock fix)",
    )
    meta.add_argument(
        "--strip-gps",
        action="store_true",
        help="Strip GPS from session policy / tagged files",
    )

    export = sub.add_parser("export", help="Export print + web JPEGs")
    export.add_argument("session", type=Path, help="Session directory")
    export.add_argument(
        "--pack",
        default="default",
        help="Export pack name (default)",
    )
    export.add_argument(
        "--no-strip",
        action="store_true",
        help="Keep GPS and camera serial metadata in exported JPEGs",
    )

    status = sub.add_parser("status", help="Show session status")
    status.add_argument("session", type=Path, help="Session directory")
    status.add_argument("--json", action="store_true", dest="as_json")

    acceptance = sub.add_parser(
        "acceptance",
        help="GSD-332: count the files at each stage and print pass or fail",
    )
    acceptance.add_argument(
        "session",
        nargs="+",
        type=Path,
        help="Session directory (give every shoot of the run)",
    )
    acceptance.add_argument(
        "--stage",
        default="all",
        help="Stage 1-7, a comma list, or 'all' (default: all)",
    )
    acceptance.add_argument(
        "--card",
        type=Path,
        default=None,
        help="Card folder to count RAFs against (stage 1)",
    )
    acceptance.add_argument(
        "--now",
        type=float,
        default=None,
        help="Treat this unix time as now (cooling-off checks)",
    )
    acceptance.add_argument("--json", action="store_true", dest="as_json")

    sync = sub.add_parser(
        "sync", help="Sync one session with the NAS over rsync/SSH (no SMB)"
    )
    sync.add_argument("session", type=Path, help="Session directory")
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would move and change nothing",
    )
    sync_mode = sync.add_mutually_exclusive_group()
    sync_mode.add_argument(
        "--push",
        dest="mode",
        action="store_const",
        const="push",
        help="Send finished work + decision files (default); --raws adds bulk RAWs",
    )
    sync_mode.add_argument(
        "--pull",
        dest="mode",
        action="store_const",
        const="pull",
        help="Fetch decision files + the RAWs the selects ask for",
    )
    sync.add_argument(
        "--raws",
        action="store_true",
        help="Include raw/ files (push: all RAWs; pull: every RAW on the NAS)",
    )
    sync.add_argument(
        "--cache",
        type=Path,
        default=None,
        help="Write pulled files under this local cache folder instead of the session",
    )
    sync.add_argument(
        "--root",
        default=None,
        help="Local folder to use as the other side (offline/testing); omit to use SSH",
    )
    sync.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    sync.add_argument(
        "--remote-root",
        default=None,
        help="Sync root on the NAS (default: config sync_remote_root)",
    )
    sync.add_argument("--json", action="store_true", dest="as_json")
    sync.set_defaults(mode="push")

    evict = sub.add_parser(
        "evict",
        help="Remove local raw/ copies after a verified NAS backup (GSD-311)",
    )
    evict.add_argument("session", type=Path, help="Session directory")
    evict.add_argument(
        "--dry-run", action="store_true", help="Show what would be removed, remove nothing"
    )
    evict.add_argument(
        "--root",
        default=None,
        help="Local folder standing in for the NAS tree (offline/testing)",
    )
    evict.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    evict.add_argument(
        "--remote-root",
        default=None,
        help="Canonical NAS RAW tree root (default: config nas_archive_root or sync_remote_root)",
    )
    evict.add_argument("--json", action="store_true", dest="as_json")

    hygiene = sub.add_parser(
        "hygiene",
        help="Per-session hygiene: undecided, purge-eligible, kept RAWs (GSD-306)",
    )
    hygiene.add_argument("session", type=Path, help="Session directory")
    hygiene.add_argument("--json", action="store_true", dest="as_json")
    hygiene.add_argument(
        "--cooling-off-days",
        type=int,
        default=None,
        help="Set this shoot's cooling-off override in days (saved in session.yaml)",
    )
    hygiene.add_argument(
        "--clear-cooling-off-days",
        action="store_true",
        help="Drop this shoot's cooling-off override and use the config value",
    )

    purge = sub.add_parser(
        "purge",
        help="Purge rejected masters after the cooling-off period (GSD-306)",
    )
    purge.add_argument("session", type=Path, help="Session directory")
    purge.add_argument(
        "--dry-run",
        action="store_true",
        help="List every file that would be deleted; delete nothing (default review step)",
    )
    purge.add_argument(
        "--confirm",
        default=None,
        help=f"Confirmation word ({PURGE_CONFIRM}) required for a real run",
    )
    purge.add_argument(
        "--expected-images",
        type=int,
        default=None,
        help="Refuse the run if the reviewed image count changed",
    )
    purge.add_argument(
        "--expected-files",
        type=int,
        default=None,
        help="Refuse the run if the reviewed file count changed",
    )
    purge.add_argument("--json", action="store_true", dest="as_json")

    web = sub.add_parser("web", help="Local visual cull UI (proof grid)")
    web.add_argument("--port", type=int, default=8000, help="Port (default: 8000)")

    sframes = sub.add_parser(
        "sessionize-frames",
        help="Ordered frame list and ranked time-gap split proposals (GSD-299)",
    )
    sframes.add_argument(
        "path", type=Path, help="Parent folder (card copy or backlog folder)"
    )
    sframes.add_argument(
        "--gap-minutes",
        dest="gap_minutes",
        type=float,
        default=None,
        help="Split proposal threshold in minutes (default: config, 90)",
    )
    sframes.add_argument(
        "--work-dir",
        dest="work_dir",
        type=Path,
        default=None,
        help=(
            "Cache folder for extracted previews "
            "(default: ~/.local/share/domestic-soul-sniper/sessionize-previews/<hash>)"
        ),
    )
    sframes.add_argument(
        "--no-previews",
        action="store_true",
        help="Skip preview extraction (frames and gaps only)",
    )
    sframes.add_argument(
        "--no-rt-fallback",
        action="store_true",
        help="Skip RawTherapee fallback for raws without an embedded preview",
    )
    sframes.add_argument("--json", action="store_true", dest="as_json")

    watch = sub.add_parser(
        "watch-cards",
        help="Open the sessionizer when a card is inserted (GSD-310)",
    )
    watch.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=None,
        help="Mounted card folder to check (omit with --watch)",
    )
    watch.add_argument(
        "--watch",
        action="store_true",
        help="Poll mount roots (/Volumes, /run/media/<user>) for new cards",
    )
    watch.add_argument(
        "--port",
        type=int,
        default=8000,
        help="photo web port (default: 8000)",
    )
    watch.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Watcher state folder (default: ~/.local/share/domestic-soul-sniper/cards)",
    )
    watch.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open a browser; print the URL or one-line command",
    )
    watch.add_argument(
        "--poll-seconds",
        type=float,
        default=2.0,
        help="Poll interval for --watch (default: 2)",
    )
    watch.add_argument(
        "--root",
        action="append",
        type=Path,
        default=None,
        help="Mount root to watch with --watch (repeatable)",
    )
    watch.add_argument(
        "--max-polls",
        type=int,
        default=None,
        help="Stop --watch after N polls (testing)",
    )
    watch.add_argument("--json", action="store_true", dest="as_json")

    catalog = sub.add_parser("catalog", help="Cross-library photo catalog (SQLite)")
    catalog_sub = catalog.add_subparsers(dest="catalog_command", required=True)

    cat_init = catalog_sub.add_parser(
        "init", help="Create or migrate the catalog database"
    )
    cat_init.add_argument("--db", type=Path, default=None, help="Catalog DB path")

    cat_status = catalog_sub.add_parser("status", help="Show catalog status")
    cat_status.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_status.add_argument("--json", action="store_true", dest="as_json")

    cat_stats = catalog_sub.add_parser("stats", help="Show catalog totals")
    cat_stats.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_stats.add_argument("--source", default=None, help="Filter by source share")
    cat_stats.add_argument(
        "--year", type=int, default=None, help="Filter by folder year"
    )
    cat_stats.add_argument("--json", action="store_true", dest="as_json")

    cat_scan = catalog_sub.add_parser(
        "scan", help="Scan a local folder (metadata only, resumable per chunk)"
    )
    cat_scan.add_argument(
        "path", type=Path, help="Local parent folder to scan (read-only)"
    )
    cat_scan.add_argument(
        "--source-id",
        dest="source_id",
        default=None,
        help="Catalog source name (default: folder basename)",
    )
    cat_scan.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_scan.add_argument("--json", action="store_true", dest="as_json")

    cat_scan_remote = catalog_sub.add_parser(
        "scan-remote",
        help="Scan a NAS folder over SSH (metadata only, resumable per chunk)",
    )
    cat_scan_remote.add_argument(
        "remote_root",
        help="Share root on the NAS (read-only), e.g. '/volume1/Family Photos'",
    )
    cat_scan_remote.add_argument(
        "--source-id",
        dest="source_id",
        default=None,
        help="Catalog source name (default: basename of remote_root)",
    )
    cat_scan_remote.add_argument(
        "--chunk",
        action="append",
        default=None,
        help="Root-relative chunk to scan, e.g. 2021/2021-07 or . (repeatable)",
    )
    cat_scan_remote.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    cat_scan_remote.add_argument(
        "--python",
        default=None,
        help="Remote python interpreter (default: config nas_python)",
    )
    cat_scan_remote.add_argument(
        "--db", type=Path, default=None, help="Catalog DB path"
    )
    cat_scan_remote.add_argument("--json", action="store_true", dest="as_json")

    cat_report = catalog_sub.add_parser(
        "report",
        help="Per-folder totals + by-format breakdown (scoreboard comment input)",
    )
    cat_report.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_report.add_argument("--source", default=None, help="Source share name")
    cat_report.add_argument(
        "--chunk", default=None, help="Root-relative chunk, e.g. 2021/2021-07 or ."
    )
    cat_report.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write the Markdown scoreboard snapshot to this path (e.g. report.md)",
    )
    cat_report.add_argument(
        "--history",
        type=Path,
        default=None,
        help=(
            "Snapshot history file (JSONL); default is docs/scoreboard-history.jsonl "
            "in this repo"
        ),
    )
    cat_report.add_argument(
        "--append-history",
        action="store_true",
        help="Append a history row for the current catalog state (use with --out)",
    )
    cat_report.add_argument(
        "--history-date",
        default=None,
        help="Date for the appended history row, YYYY-MM-DD (default: today)",
    )
    cat_report.add_argument("--json", action="store_true", dest="as_json")

    cat_months = catalog_sub.add_parser(
        "months",
        help="One row per folder-month: size, file count, per-format counts, capture months",
    )
    cat_months.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_months.add_argument("--source", default=None, help="Filter by source share")
    cat_months.add_argument(
        "--sort",
        default="bytes",
        choices=("bytes", "count", "files"),
        help="Sort key, largest first (default: bytes; count = image files)",
    )
    cat_months.add_argument("--json", action="store_true", dest="as_json")
    cat_months.add_argument("--csv", action="store_true", dest="as_csv")

    cat_files = catalog_sub.add_parser(
        "files", help="List files for one folder-month (drill-down, largest first)"
    )
    cat_files.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_files.add_argument("--source", default=None, help="Filter by source share")
    cat_files.add_argument(
        "--month",
        default=None,
        help="Folder-month to list, e.g. 2003-03 (physical folder)",
    )
    cat_files.add_argument(
        "--capture-month",
        dest="capture_month",
        default=None,
        help="Filter by corrected capture month, e.g. 2003-03 (by corrected date)",
    )
    cat_files.add_argument(
        "--sort",
        default="size",
        choices=("size", "date"),
        help="Sort key (default: size, largest first; date = oldest capture first)",
    )
    cat_files.add_argument(
        "--limit", type=int, default=50, help="Max rows to show (default: 50)"
    )
    cat_files.add_argument("--json", action="store_true", dest="as_json")

    cat_months_by_date = catalog_sub.add_parser(
        "months-by-date",
        help="Month aggregates bucketed by best-available (corrected) date",
    )
    cat_months_by_date.add_argument(
        "--db", type=Path, default=None, help="Catalog DB path"
    )
    cat_months_by_date.add_argument(
        "--source", default=None, help="Filter by source share"
    )
    cat_months_by_date.add_argument("--json", action="store_true", dest="as_json")

    cat_otd = catalog_sub.add_parser(
        "on-this-day",
        help="On This Day home view: frames across years for one calendar day (MM-DD)",
    )
    cat_otd.add_argument(
        "month_day",
        nargs="?",
        default=None,
        help="Calendar day as MM-DD (default: today)",
    )
    cat_otd.add_argument(
        "--day", default=None, dest="day_flag", help="Calendar day as MM-DD (alias)"
    )
    cat_otd.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_otd.add_argument("--source", default=None, help="Filter by source share")
    cat_otd.add_argument("--json", action="store_true", dest="as_json")

    cat_strip = catalog_sub.add_parser(
        "strip", help="Neighbor-day strip: previous, selected, next day by best date"
    )
    cat_strip.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_strip.add_argument("--source", default=None, help="Filter by source share")
    cat_strip.add_argument("--month", default=None, help="Catalog month YYYY-MM")
    cat_strip.add_argument("--day", default=None, help="Selected day YYYY-MM-DD")
    cat_strip.add_argument("--limit", type=int, default=48, help="Max frames per day")
    cat_strip.add_argument("--json", action="store_true", dest="as_json")

    cat_sharpness = catalog_sub.add_parser(
        "sharpness",
        help="Score proof sharpness for catalog rows and store the hint (GSD-88)",
    )
    cat_sharpness.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_sharpness.add_argument("--source", default=None, help="Filter by source share")
    cat_sharpness.add_argument("--month", default=None, help="Folder month YYYY-MM")
    cat_sharpness.add_argument("--month-day", dest="month_day", default=None, help="Capture day MM-DD")
    cat_sharpness.add_argument("--filename", default=None, help="Part of the file name")
    cat_sharpness.add_argument("--format", dest="format", default=None, help="Frame class, e.g. jpeg")
    cat_sharpness.add_argument(
        "--state", default="all", choices=("all", "unmarked", "keep", "reject"),
        help="Filter by cull state (default: all)",
    )
    cat_sharpness.add_argument(
        "--limit", type=int, default=60, help="Max rows to score this run (default: 60)"
    )
    cat_sharpness.add_argument(
        "--rescore", action="store_true", help="Score rows that already have a score"
    )
    cat_sharpness.add_argument("--json", action="store_true", dest="as_json")

    cat_correct = catalog_sub.add_parser(
        "correct",
        help="Record date corrections in catalog/session manifest (originals untouched)",
    )
    cat_correct.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_correct.add_argument(
        "--offset", type=int, default=None, help="Uniform datetime offset in seconds"
    )
    cat_correct.add_argument("--month", default=None, help="Folder month YYYY-MM")
    cat_correct.add_argument("--source", default=None, help="Source share filter")
    cat_correct.add_argument(
        "--path",
        action="append",
        default=None,
        dest="paths",
        help="Root-relative path prefix to correct (repeatable)",
    )
    cat_correct.add_argument(
        "--session",
        type=Path,
        default=None,
        dest="session_path",
        help="Session directory (scope + mirror offset/frame correction into session.yaml)",
    )
    cat_correct.add_argument(
        "--frame", default=None, help="Single frame path for a corrected_dt override"
    )
    cat_correct.add_argument(
        "--corrected-dt",
        default=None,
        dest="corrected_dt",
        help="Corrected datetime for --frame, 'YYYY-MM-DD HH:MM[:SS]'",
    )
    cat_correct.add_argument(
        "--confidence", type=float, default=1.0, help="Correction confidence (0-1)"
    )
    cat_correct.add_argument("--json", action="store_true", dest="as_json")

    cat_snapshot = catalog_sub.add_parser(
        "snapshot",
        help="Create an immutable catalog snapshot; --push to the NAS control folder or --pull one back",
    )
    snap_mode = cat_snapshot.add_mutually_exclusive_group()
    snap_mode.add_argument(
        "--push",
        action="store_true",
        help="Create a snapshot and push it to the control folder",
    )
    snap_mode.add_argument(
        "--pull",
        action="store_true",
        help="Pull the latest (or --snapshot) snapshot from the control folder",
    )
    cat_snapshot.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    cat_snapshot.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Local snapshot directory (create) or local snapshots store (pull)",
    )
    cat_snapshot.add_argument(
        "--snapshot", default=None, help="Snapshot id to pull (default: latest)"
    )
    cat_snapshot.add_argument(
        "--root",
        default=None,
        help="Local control folder root (offline/testing); omit to use SSH host + remote root",
    )
    cat_snapshot.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    cat_snapshot.add_argument(
        "--remote-root",
        default=None,
        help="Control folder root on the NAS (default: config snapshot_remote_root)",
    )
    cat_snapshot.add_argument("--json", action="store_true", dest="as_json")

    cat_restore = catalog_sub.add_parser(
        "restore",
        help="Rebuild a local catalog from a snapshot and verify it against the manifest",
    )
    cat_restore.add_argument("snapshot", help="Snapshot directory path or snapshot id")
    cat_restore.add_argument(
        "--db", type=Path, default=None, help="Target catalog DB path"
    )
    cat_restore.add_argument(
        "--snapshots-dir",
        type=Path,
        default=None,
        help="Local snapshots store used to resolve a snapshot id (default: config snapshot_dir)",
    )
    cat_restore.add_argument(
        "--force", action="store_true", help="Overwrite an existing non-empty catalog"
    )
    cat_restore.add_argument("--json", action="store_true", dest="as_json")

    cat_shards = catalog_sub.add_parser(
        "shards",
        help="Append-only shard store on the NAS control folder (GSD-312)",
    )
    shards_sub = cat_shards.add_subparsers(dest="shards_command", required=True)

    sh_push = shards_sub.add_parser(
        "push",
        help="Publish per-chunk shards (same shard twice is a quiet no-op)",
    )
    sh_push.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    sh_push.add_argument("--source", default=None, help="Source share name")
    sh_push.add_argument(
        "--chunk",
        action="append",
        default=None,
        help="Root-relative chunk to publish, e.g. 2021/2021-07 or . (repeatable)",
    )
    sh_push.add_argument(
        "--run", default=None, help="Override the scan run id recorded in the manifest"
    )
    sh_push.add_argument(
        "--root",
        default=None,
        help="Local control folder root (offline/testing); omit to use SSH host + remote root",
    )
    sh_push.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    sh_push.add_argument(
        "--remote-root",
        default=None,
        help="Control folder root on the NAS (default: config snapshot_remote_root)",
    )
    sh_push.add_argument("--json", action="store_true", dest="as_json")

    sh_pull = shards_sub.add_parser(
        "pull",
        help="Fetch missing shards and merge them into the existing local catalog",
    )
    sh_pull.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    sh_pull.add_argument("--root", default=None, help="Local control folder root")
    sh_pull.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    sh_pull.add_argument("--remote-root", default=None, help="Control folder root on the NAS")
    sh_pull.add_argument("--cache", type=Path, default=None, help="Local shard cache dir")
    sh_pull.add_argument(
        "--rebuild", action="store_true", help="Rebuild the catalog purely from shards"
    )
    sh_pull.add_argument(
        "--force", action="store_true", help="Allow rebuild over an existing non-empty catalog"
    )
    sh_pull.add_argument("--json", action="store_true", dest="as_json")

    sh_rebuild = shards_sub.add_parser(
        "rebuild",
        help="Delete the local catalog and rebuild it purely from shards (same totals)",
    )
    sh_rebuild.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    sh_rebuild.add_argument("--root", default=None, help="Local control folder root")
    sh_rebuild.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    sh_rebuild.add_argument("--remote-root", default=None, help="Control folder root on the NAS")
    sh_rebuild.add_argument("--cache", type=Path, default=None, help="Local shard cache dir")
    sh_rebuild.add_argument(
        "--force", action="store_true", help="Allow rebuild over an existing non-empty catalog"
    )
    sh_rebuild.add_argument("--json", action="store_true", dest="as_json")

    sh_status = shards_sub.add_parser(
        "status", help="Show the append-only shard manifest totals"
    )
    sh_status.add_argument("--db", type=Path, default=None, help="Unused; accepted for symmetry")
    sh_status.add_argument("--root", default=None, help="Local control folder root")
    sh_status.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    sh_status.add_argument("--remote-root", default=None, help="Control folder root on the NAS")
    sh_status.add_argument(
        "--verify", action="store_true", help="Verify every active shard payload checksum and count"
    )
    sh_status.add_argument("--json", action="store_true", dest="as_json")

    cat_dupes = catalog_sub.add_parser(
        "dupes",
        help="Exact-duplicate detection: size candidates, sha256 hash pass, report (deletes nothing)",
    )
    dupes_sub = cat_dupes.add_subparsers(dest="dupes_command", required=True)

    dupes_cand = dupes_sub.add_parser(
        "candidates",
        help="Group catalog files by identical size (catalog only, no file reads)",
    )
    dupes_cand.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_cand.add_argument("--source", default=None, help="Filter by source share")
    dupes_cand.add_argument(
        "--month",
        default=None,
        help="Only size-groups with a file in this folder-month (YYYY-MM)",
    )
    dupes_cand.add_argument("--json", action="store_true", dest="as_json")

    dupes_hash = dupes_sub.add_parser(
        "hash",
        help="Stream-hash candidate files (local folder or SSH) and store sha256 + hashed_at",
    )
    dupes_hash.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_hash.add_argument("--source", default=None, help="Filter by source share")
    dupes_hash.add_argument(
        "--month",
        default=None,
        help="Hash only candidates in this folder-month (YYYY-MM)",
    )
    dupes_hash.add_argument(
        "--root",
        default=None,
        help="Local folder standing in for the share root (offline/testing); omit to use SSH",
    )
    dupes_hash.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    dupes_hash.add_argument(
        "--remote-root",
        default=None,
        help="Share root on the NAS (default: root_path recorded by the last scan of that source)",
    )
    dupes_hash.add_argument(
        "--python",
        default=None,
        help="Remote python interpreter (default: config nas_python)",
    )
    dupes_hash.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Files per hash round trip (default: 25)",
    )
    dupes_hash.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            "Hash at most N files this run; with --order potential the cutoff "
            "lands between whole size-groups, so a run may pass N slightly"
        ),
    )
    dupes_hash.add_argument(
        "--order",
        choices=("potential", "path"),
        default="potential",
        help=(
            "File order: potential = whole same-size groups, biggest possible "
            "saving first (default); path = old alphabetical folder walk"
        ),
    )
    dupes_hash.add_argument(
        "--hash-timeout",
        type=float,
        default=None,
        help=(
            "Seconds one hash request may take over SSH (default: 1800; raise "
            "it for folders holding several multi-GB files)"
        ),
    )
    dupes_hash.add_argument("--json", action="store_true", dest="as_json")

    dupes_rep = dupes_sub.add_parser(
        "report",
        help="Exact-duplicate groups (same sha256), reclaimable bytes per folder-month, keeper pick",
    )
    dupes_rep.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_rep.add_argument("--source", default=None, help="Filter by source share")
    dupes_rep.add_argument(
        "--month",
        default=None,
        help="Only groups with a file in this folder-month (YYYY-MM)",
    )
    dupes_rep.add_argument(
        "--push",
        action="store_true",
        help="Also write dupes-report.json/.md into the NAS control folder dupes/",
    )
    dupes_rep.add_argument(
        "--root",
        default=None,
        help="With --push: local control folder root (offline/testing); omit to use SSH",
    )
    dupes_rep.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    dupes_rep.add_argument(
        "--remote-root",
        default=None,
        help="Control folder dupes root on the NAS (default: config dupes_remote_root)",
    )
    dupes_rep.add_argument("--json", action="store_true", dest="as_json")

    reclaim = sub.add_parser(
        "reclaim",
        help="Dedupe reclaim: per folder-month delete lists and a gated delete (GSD-345)",
    )
    reclaim_sub = reclaim.add_subparsers(dest="reclaim_command", required=True)

    rl_manifest = reclaim_sub.add_parser(
        "manifest",
        help="Write a delete list: one folder-month from the report, or --from-marks from the owner queue",
    )
    rl_manifest.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    rl_manifest.add_argument("--source", default=None, help="Source share name")
    rl_manifest.add_argument(
        "--folder",
        default=None,
        help="Folder path from the report (e.g. 2014/2014-03); omit when the month has one folder",
    )
    rl_manifest.add_argument("--month", default=None, help="Folder-month label (YYYY-MM)")
    rl_manifest.add_argument(
        "--from-marks",
        action="store_true",
        help="Build from the owner's duplicate delete queue (GSD-346) instead of the report",
    )
    rl_manifest.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Manifest folder (default: ~/.local/share/domestic-soul-sniper/reclaim-manifests)",
    )
    rl_manifest.add_argument("--json", action="store_true", dest="as_json")

    rl_dry = reclaim_sub.add_parser(
        "dry-run",
        help="Print a manifest's copy count and exact bytes; delete nothing",
    )
    rl_dry.add_argument("--manifest", type=Path, required=True, help="Manifest JSON path")
    rl_dry.add_argument(
        "--db", type=Path, default=None, help="Catalog DB path to check agreement against"
    )
    rl_dry.add_argument("--json", action="store_true", dest="as_json")

    rl_approve = reclaim_sub.add_parser(
        "approve",
        help="Record the owner's review of one manifest (binds approval to the list hash)",
    )
    rl_approve.add_argument("--manifest", type=Path, required=True, help="Manifest JSON path")
    rl_approve.add_argument(
        "--approver", required=True, help="Name of the person who reviewed the list"
    )
    rl_approve.add_argument("--note", default=None, help="Short review note")
    rl_approve.add_argument(
        "--key-file",
        default=None,
        help="Approval signing key (default: ~/.local/share/domestic-soul-sniper/reclaim-approval.key)",
    )
    rl_approve.add_argument("--json", action="store_true", dest="as_json")

    rl_delete = reclaim_sub.add_parser(
        "delete",
        help=(
            "Delete the copies on an approved manifest on the NAS "
            f"(needs --confirm {RECLAIM_CONFIRM})"
        ),
    )
    rl_delete.add_argument("--manifest", type=Path, required=True, help="Manifest JSON path")
    rl_delete.add_argument(
        "--confirm",
        default=None,
        help=f"Confirmation word ({RECLAIM_CONFIRM}) required for a real run",
    )
    rl_delete.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    rl_delete.add_argument(
        "--host", default=None, help="SSH host alias (default: config nas_host)"
    )
    rl_delete.add_argument(
        "--remote-root",
        default=None,
        help="Share root on the NAS (default: the source's last scan root)",
    )
    rl_delete.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Local stand-in folder for the share root (offline rehearsal and tests only)",
    )
    rl_delete.add_argument("--python", default=None, help="Python on the NAS")
    rl_delete.add_argument(
        "--expected-files",
        type=int,
        default=None,
        help="Refuse the run if the reviewed copy count changed",
    )
    rl_delete.add_argument(
        "--expected-bytes",
        type=int,
        default=None,
        help="Refuse the run if the reviewed byte total changed",
    )
    rl_delete.add_argument(
        "--min-age-hours",
        type=float,
        default=None,
        help=(
            "Refuse the run until the approval is this many hours old "
            "(owner call; no wait when omitted)"
        ),
    )
    rl_delete.add_argument(
        "--key-file",
        default=None,
        help="Approval signing key (default: ~/.local/share/domestic-soul-sniper/reclaim-approval.key)",
    )
    rl_delete.add_argument("--json", action="store_true", dest="as_json")

    rl_record = reclaim_sub.add_parser(
        "record",
        help=(
            "Mark the rows a real delete removed as gone in the catalog "
            "(step after the delete; touches no file)"
        ),
    )
    rl_record.add_argument("--manifest", type=Path, required=True, help="Manifest JSON path")
    rl_record.add_argument(
        "--result",
        type=Path,
        default=None,
        help="Delete result JSON path (default: <manifest>.result.json beside the manifest)",
    )
    rl_record.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    rl_record.add_argument("--json", action="store_true", dest="as_json")

    dupes_twins = dupes_sub.add_parser(
        "twins",
        help="Every identical copy of one catalog file, with the keeper-rule suggestion",
    )
    dupes_twins.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_twins.add_argument("--source", required=True, help="Source share name")
    dupes_twins.add_argument("--path", required=True, help="Share-relative path")
    dupes_twins.add_argument("--json", action="store_true", dest="as_json")

    dupes_mark = dupes_sub.add_parser(
        "mark",
        help="Mark one copy of a duplicate set keep / delete / clear (GSD-346)",
    )
    dupes_mark.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_mark.add_argument("--source", required=True, help="Source share name")
    dupes_mark.add_argument(
        "--path", required=True, action="append", help="Share-relative path (repeatable)"
    )
    dupes_mark.add_argument(
        "--action", required=True, choices=("keep", "delete", "clear"),
        help="Verdict for this copy",
    )

    dupes_export = dupes_sub.add_parser(
        "export", help="The queued deletion list (owner-marked duplicate copies)"
    )
    dupes_export.add_argument("--db", type=Path, default=None, help="Catalog DB path")
    dupes_export.add_argument("--source", default=None, help="Filter by source share")
    dupes_export.add_argument("--csv", type=Path, default=None, help="Write CSV here")
    dupes_export.add_argument("--json", action="store_true", dest="as_json")

    plexspike = sub.add_parser(
        "plex-spike", help="GSD-304 Plex layout test helpers (test tree only)"
    )
    plex_sub = plexspike.add_subparsers(dest="plex_command", required=True)

    ps_setup = plex_sub.add_parser(
        "setup", help="Build the two throwaway test trees on the NAS"
    )
    ps_setup.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    ps_setup.add_argument(
        "--root",
        default="/volume1/Media/Scratch/gsd-304-plex-test",
        help="Throwaway test tree root (Media Scratch or the control folder plex-test)",
    )
    ps_setup.add_argument("--stage-dir", type=Path, default=None)
    ps_setup.add_argument("--manifest", type=Path, default=None)
    ps_setup.add_argument("--json", action="store_true", dest="as_json")

    ps_obs = plex_sub.add_parser(
        "observe", help="Create/scan two test Plex libraries and save evidence"
    )
    ps_obs.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    ps_obs.add_argument("--plex-url", default=None)
    ps_obs.add_argument(
        "--root",
        default="/volume1/Media/Scratch/gsd-304-plex-test",
        help="Throwaway test tree root (Media Scratch or the control folder plex-test)",
    )
    ps_obs.add_argument("--timeout", type=float, default=120.0)
    ps_obs.add_argument("--interval", type=float, default=3.0)
    ps_obs.add_argument("--out", type=Path, default=None)
    ps_obs.add_argument("--reuse", action="store_true")
    ps_obs.add_argument("--json", action="store_true", dest="as_json")

    ps_clean = plex_sub.add_parser(
        "cleanup", help="Delete both test Plex libraries and the test tree"
    )
    ps_clean.add_argument("--host", default=None, help="SSH host alias (default: config nas_host)")
    ps_clean.add_argument("--plex-url", default=None)
    ps_clean.add_argument(
        "--root",
        default="/volume1/Media/Scratch/gsd-304-plex-test",
        help="Throwaway test tree root (Media Scratch or the control folder plex-test)",
    )
    ps_clean.add_argument("--report", type=Path, default=None)
    ps_clean.add_argument("--json", action="store_true", dest="as_json")

    return p


def _catalog_db_path(args: argparse.Namespace) -> Path:
    if args.db is not None:
        return args.db.expanduser()
    cfg = load_config() or UserConfig()
    return Path(cfg.catalog_path).expanduser()


def _run_catalog_dupes(args: argparse.Namespace, db_path: Path) -> int:
    if args.dupes_command == "candidates":
        payload = find_candidates(db_path, source=args.source, month=args.month)
        if args.as_json:
            print(catalog_to_json(payload))
        else:
            print(format_candidates_human(payload))
        return 0
    if args.dupes_command == "hash":
        result = hash_candidates(
            db_path,
            source=args.source,
            month=args.month,
            host=args.host,
            remote_root=args.remote_root,
            local_root=args.root,
            python=args.python,
            batch_size=(
                args.batch_size if args.batch_size is not None else HASH_BATCH_SIZE
            ),
            limit=args.limit,
            order=args.order,
            hash_timeout=(
                args.hash_timeout
                if args.hash_timeout is not None
                else HASH_SSH_TIMEOUT
            ),
        )
        if args.as_json:
            print(catalog_to_json(result))
        else:
            print(format_hash_human(result))
        return 0
    if args.dupes_command == "report":
        payload = duplicate_report(db_path, source=args.source, month=args.month)
        pushed = None
        if args.push:
            pushed = push_report(
                payload,
                host=args.host,
                remote_root=args.remote_root,
                local_root=args.root,
            )
            payload["pushed"] = pushed
        if args.as_json:
            print(catalog_to_json(payload))
        else:
            print(format_dupes_report_human(payload))
            if pushed:
                print(f"pushed:   {pushed['path']}")
        return 0
    if args.dupes_command == "twins":
        from .dupes import dupe_twins

        payload = dupe_twins(db_path, source=args.source, relative_path=args.path)
        if args.as_json:
            print(catalog_to_json(payload))
        else:
            twins = payload.get("twins") or []
            if payload.get("no_fingerprint"):
                print(f"{args.source}:{args.path} has no sha256 — cannot find twins yet")
                return 1
            print(f"copies: {len(twins)}  reclaim if all-but-keeper: {payload.get('reclaimable_bytes', 0)} bytes")
            for t in twins:
                role = "KEEPER" if t.get("suggested_keeper") else "copy"
                star = "*" if t.get("is_query_file") else " "
                mark = t.get("dupe_action") or "-"
                print(f" {star} [{role:6}] mark={mark:6} {t['source']}:{t['relative_path']}")
        return 0
    if args.dupes_command == "mark":
        from .dupes import mark_dupe

        results = [
            mark_dupe(db_path, source=args.source, relative_path=p, action=args.action)
            for p in args.path
        ]
        if args.as_json:
            print(catalog_to_json({"marked": results}))
        else:
            for r in results:
                print(f"marked {r['action'] if 'action' in r else args.action:>6}: {r['source']}:{r['relative_path']}")
        return 0
    if args.dupes_command == "export":
        from .dupes import delete_manifest, manifest_csv

        manifest = delete_manifest(db_path, source=args.source)
        if args.csv:
            args.csv.write_text(manifest_csv(manifest), encoding="utf-8")
            print(f"csv:      {args.csv}")
        if args.as_json:
            print(catalog_to_json(manifest))
        else:
            print(
                f"queued:   {manifest['count']} files · {manifest['reclaim_bytes']} bytes "
                f"({manifest['reclaim_gb']:.2f} GB)"
            )
        return 0
    print(f"error: unknown catalog dupes command {args.dupes_command}", file=sys.stderr)
    return 2


def _run_reclaim(args: argparse.Namespace, db_path: Path | None) -> int:
    from .reclaim import (
        approve_manifest,
        build_manifest,
        build_manifest_from_marks,
        delete_manifest,
        dry_run_manifest,
        format_delete_human,
        format_dry_run_human,
        format_manifest_human,
        format_record_human,
        load_manifest,
        record_delete,
        write_manifest,
    )

    if args.reclaim_command == "manifest":
        if args.from_marks:
            manifest = build_manifest_from_marks(
                db_path, source=args.source, month=args.month
            )
        else:
            if not args.source or not args.month:
                print("error: report manifests need --source and --month (or use --from-marks)",
                      file=sys.stderr)
                return 2
            manifest = build_manifest(
                db_path,
                source=args.source,
                month=args.month,
                folder=args.folder,
            )
        out_path = write_manifest(manifest, args.out)
        if args.as_json:
            print(catalog_to_json({**manifest, "path": str(out_path)}))
        else:
            print(format_manifest_human(manifest))
            blocked = manifest.get("blocked_sets") or []
            if blocked:
                print(f"blocked:  {len(blocked)} set(s) with no survivor — un-queue one copy first")
                for b in blocked[:8]:
                    print(f"  {b['sha256'][:12]}  {b['size_bytes'] / 1e9:.2f} GB: {b['reason']}")
            print(f"wrote:    {out_path}")
        return 0
    if args.reclaim_command == "dry-run":
        manifest = load_manifest(args.manifest)
        payload = dry_run_manifest(manifest, db_path=args.db)
        if args.as_json:
            print(catalog_to_json(payload))
        else:
            print(format_dry_run_human(payload))
        return 0 if payload["ok"] else 1
    if args.reclaim_command == "approve":
        manifest = approve_manifest(
            args.manifest, approver=args.approver, note=args.note, key_path=args.key_file
        )
        if args.as_json:
            print(catalog_to_json(manifest))
        else:
            approval = manifest["approval"]
            print(
                f"approved: {manifest['manifest_id']} by {approval['approver']} "
                f"at {approval['approved_at']} copies={approval['copies']} "
                f"bytes={approval['bytes']}"
            )
        return 0
    if args.reclaim_command == "delete":
        manifest = load_manifest(args.manifest)
        result = delete_manifest(
            manifest,
            confirm=args.confirm,
            db_path=args.db if args.db is not None else db_path,
            host=args.host,
            remote_root=args.remote_root,
            local_root=str(args.root) if args.root is not None else None,
            python=args.python,
            expected_files=args.expected_files,
            expected_bytes=args.expected_bytes,
            min_age_hours=args.min_age_hours,
            manifest_file=args.manifest,
            key_path=args.key_file,
        )
        if args.as_json:
            print(catalog_to_json(result))
        else:
            print(format_delete_human(result))
        return 0
    if args.reclaim_command == "record":
        manifest = load_manifest(args.manifest)
        result_path = args.result
        if result_path is None:
            result_path = args.manifest.with_name(args.manifest.stem + ".result.json")
        if not result_path.is_file():
            print(f"error: delete result not found: {result_path}", file=sys.stderr)
            return 1
        delete_result = json.loads(result_path.read_text(encoding="utf-8"))
        payload = record_delete(
            manifest,
            delete_result,
            db_path=args.db if args.db is not None else db_path,
        )
        if args.as_json:
            print(catalog_to_json({k: v for k, v in payload.items() if k != "paths_recorded"}))
        else:
            print(format_record_human(payload))
        return 0 if payload["matches_result"] and payload["delete_errors"] == 0 else 1
    print(f"error: unknown reclaim command {args.reclaim_command}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "setup":
            run_setup(force=bool(args.force))
            return 0

        if args.command == "catalog":
            db_path = _catalog_db_path(args)
            if args.catalog_command == "init":
                result = init_catalog(db_path)
                state = "new" if result["created"] else "existing"
                print(
                    f"Catalog ready: {result['path']} "
                    f"(schema v{result['schema_version']}, {state})"
                )
                return 0
            if args.catalog_command == "status":
                st = catalog_status(db_path)
                if args.as_json:
                    print(catalog_to_json(st))
                else:
                    print(format_status_human(st))
                return 0
            if args.catalog_command == "stats":
                stats = catalog_stats(db_path, source=args.source, year=args.year)
                if args.as_json:
                    print(catalog_to_json(stats))
                else:
                    print(format_stats_human(stats))
                return 0
            if args.catalog_command == "scan":
                result = scan_local(args.path, db_path, source=args.source_id)
                if args.as_json:
                    print(catalog_to_json(result))
                else:
                    print(format_scan_human(result))
                return 0
            if args.catalog_command == "scan-remote":
                remote = scan_remote(
                    args.remote_root,
                    db_path,
                    source=args.source_id,
                    host=args.host,
                    python=args.python,
                    chunks=list(args.chunk) if args.chunk else None,
                )
                if args.as_json:
                    print(catalog_to_json(remote))
                else:
                    print(format_scan_remote_human(remote))
                return 0
            if args.catalog_command == "report":
                if args.out is not None or args.append_history:
                    if args.chunk is not None:
                        print(
                            "error: the scoreboard snapshot covers the whole catalog; "
                            "--chunk is not supported with --out/--append-history",
                            file=sys.stderr,
                        )
                        return 2
                    if args.append_history and args.out is None:
                        print(
                            "error: --append-history needs --out PATH to rewrite the report",
                            file=sys.stderr,
                        )
                        return 2
                    history_path = resolve_history_path(args.history)
                    if args.append_history and history_path is None:
                        print(
                            "error: --append-history needs --history PATH on this machine",
                            file=sys.stderr,
                        )
                        return 2
                    day = (
                        args.history_date
                        if args.history_date is not None
                        else date.today().isoformat()
                    )
                    try:
                        result = write_report(
                            db_path,
                            args.out,
                            source=args.source,
                            history_path=history_path,
                            append_history_day=day if args.append_history else None,
                        )
                    except ScoreboardError as exc:
                        print(f"error: {exc}", file=sys.stderr)
                        return 1
                    if args.as_json:
                        print(
                            catalog_to_json(
                                {
                                    "out": result["out"],
                                    "bytes": result["bytes"],
                                    "history": result["history"],
                                    "history_rows": result["history_rows"],
                                    "appended": result["appended"],
                                    "totals": result["snapshot"]["totals"],
                                }
                            )
                        )
                    else:
                        print(result["markdown"], end="")
                    return 0
                rep = folder_report(db_path, source=args.source, chunk=args.chunk)
                if args.as_json:
                    print(catalog_to_json(rep))
                else:
                    print(format_report_human(rep))
                return 0
            if args.catalog_command == "months":
                months = catalog_months(db_path, source=args.source, sort=args.sort)
                if args.as_json:
                    print(catalog_to_json(months))
                elif args.as_csv:
                    print(months_to_csv(months))
                else:
                    print(format_months_human(months))
                return 0
            if args.catalog_command == "files":
                files = catalog_files(
                    db_path,
                    source=args.source,
                    month=args.month,
                    capture_month=args.capture_month,
                    sort=args.sort,
                    limit=args.limit,
                )
                if args.as_json:
                    print(catalog_to_json(files))
                else:
                    print(format_files_human(files))
                return 0
            if args.catalog_command == "months-by-date":
                months = catalog_months_by_date(db_path, source=args.source)
                if args.as_json:
                    print(catalog_to_json(months))
                else:
                    print(format_months_by_date_human(months))
                return 0
            if args.catalog_command == "on-this-day":
                cfg = load_config() or UserConfig()
                month_day = args.day_flag or args.month_day
                try:
                    otd = build_on_this_day_home(
                        db_path,
                        month_day=month_day,
                        source=args.source,
                        archive_root=cfg.archive_root,
                        proxy_root=cfg.proxy_root,
                    )
                except ValueError as e:
                    print(f"error: {e}", file=sys.stderr)
                    return 2
                if args.as_json:
                    print(catalog_to_json(otd))
                else:
                    print(format_home_human(otd))
                return 0
            if args.catalog_command == "strip":
                strip = neighbor_strip(
                    db_path,
                    day=args.day,
                    month=args.month,
                    source=args.source,
                    limit=args.limit,
                )
                if args.as_json:
                    print(catalog_to_json(strip))
                else:
                    print(format_strip_human(strip))
                return 0
            if args.catalog_command == "correct":
                frame = args.frame
                if args.offset is not None and (frame or args.corrected_dt):
                    print(
                        "error: use either --offset or --frame with --corrected-dt",
                        file=sys.stderr,
                    )
                    return 2
                if frame or args.corrected_dt:
                    if not (frame and args.corrected_dt):
                        print(
                            "error: --frame needs --corrected-dt (and vice versa)",
                            file=sys.stderr,
                        )
                        return 2
                    result = apply_frame_correction(
                        db_path,
                        frame=frame,
                        corrected_dt=args.corrected_dt,
                        source=args.source,
                        confidence=args.confidence,
                        session_path=args.session_path,
                    )
                elif args.offset is not None:
                    result = apply_uniform_offset(
                        db_path,
                        offset_seconds=args.offset,
                        source=args.source,
                        month=args.month,
                        paths=args.paths,
                        session_path=args.session_path,
                    )
                else:
                    print(
                        "error: give --offset SECONDS or --frame PATH --corrected-dt ISO",
                        file=sys.stderr,
                    )
                    return 2
                if args.as_json:
                    print(catalog_to_json(result))
                else:
                    print(format_correction_human(result))
                return 0
            if args.catalog_command == "sharpness":
                cfg = load_config() or UserConfig(catalog_path=str(db_path))
                if not args.db:
                    db_path = Path(cfg.catalog_path).expanduser()
                try:
                    payload = score_catalog(
                        cfg,
                        db_path=db_path,
                        source=args.source,
                        month=args.month,
                        month_day=args.month_day,
                        filename=args.filename,
                        frame_class=getattr(args, "format", None),
                        state=args.state,
                        limit=args.limit,
                        rescore=bool(args.rescore),
                    )
                except (SharpnessError, ValueError) as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 2
                if args.as_json:
                    print(catalog_to_json(payload))
                else:
                    print(format_score_summary(payload))
                return 0
            if args.catalog_command == "snapshot":
                cfg = load_config() or UserConfig()
                store = Path(cfg.snapshot_dir).expanduser()
                if args.pull:
                    dest_root = args.out.expanduser() if args.out else store
                    if args.root:
                        result = pull_snapshot_local(
                            args.root, dest_root, snapshot_id=args.snapshot
                        )
                    else:
                        host = resolve_host(args.host)
                        remote_root = args.remote_root or default_remote_root(cfg)
                        result = pull_snapshot_remote(
                            host, remote_root, dest_root, snapshot_id=args.snapshot
                        )
                    if args.as_json:
                        print(catalog_to_json(result))
                    else:
                        print(format_snapshot_human(result))
                    return 0

                snap_id = new_snapshot_id()
                local_dir = args.out.expanduser() if args.out else store / snap_id
                created = create_snapshot(db_path, local_dir, snapshot_id=snap_id)
                if args.push:
                    if args.root:
                        pushed = push_snapshot_local(local_dir, args.root)
                    else:
                        host = resolve_host(args.host)
                        remote_root = args.remote_root or default_remote_root(cfg)
                        pushed = push_snapshot_remote(local_dir, host, remote_root)
                    result = {**created, **pushed}
                else:
                    result = created
                if args.as_json:
                    print(catalog_to_json(result))
                else:
                    print(format_snapshot_human(result))
                return 0
            if args.catalog_command == "restore":
                snap_arg = Path(args.snapshot).expanduser()
                if snap_arg.is_dir():
                    snap_dir = snap_arg
                else:
                    store = (
                        args.snapshots_dir.expanduser()
                        if args.snapshots_dir
                        else default_snapshot_dir()
                    )
                    snap_dir = store / args.snapshot
                result = restore_snapshot(snap_dir, db_path, force=bool(args.force))
                if args.as_json:
                    print(catalog_to_json(result))
                else:
                    print(format_restore_human(result))
                return 0
            if args.catalog_command == "shards":
                cfg = load_config() or UserConfig()
                remote_root = args.remote_root or default_remote_root(cfg)
                if args.shards_command == "push":
                    if args.root:
                        result = push_chunks_local(
                            db_path,
                            args.root,
                            source=args.source,
                            chunks=list(args.chunk) if args.chunk else None,
                            scan_run_id=args.run,
                        )
                    else:
                        host = resolve_host(args.host)
                        result = push_chunks_remote(
                            db_path,
                            host,
                            remote_root,
                            source=args.source,
                            chunks=list(args.chunk) if args.chunk else None,
                            scan_run_id=args.run,
                        )
                    if args.as_json:
                        print(catalog_to_json(result))
                    else:
                        print(format_shards_human(result))
                    return 0
                if args.shards_command == "pull":
                    if args.root:
                        result = pull_shards_local(
                            args.root,
                            db_path,
                            cache_dir=args.cache,
                            rebuild=bool(args.rebuild),
                            force=bool(args.force),
                        )
                    else:
                        host = resolve_host(args.host)
                        result = pull_shards_remote(
                            host,
                            remote_root,
                            db_path,
                            cache_dir=args.cache,
                            rebuild=bool(args.rebuild),
                            force=bool(args.force),
                        )
                    if args.as_json:
                        print(catalog_to_json(result))
                    else:
                        print(format_shards_human(result))
                    return 0
                if args.shards_command == "rebuild":
                    if args.root:
                        result = rebuild_from_store_local(
                            args.root,
                            db_path,
                            force=bool(args.force),
                            cache_dir=args.cache,
                        )
                    else:
                        host = resolve_host(args.host)
                        result = pull_shards_remote(
                            host,
                            remote_root,
                            db_path,
                            cache_dir=args.cache,
                            rebuild=True,
                            force=bool(args.force),
                        )
                    if args.as_json:
                        print(catalog_to_json(result))
                    else:
                        print(format_shards_human(result))
                    return 0
                if args.shards_command == "status":
                    if args.root:
                        result = shard_status_local(args.root, verify=bool(args.verify))
                    else:
                        host = resolve_host(args.host)
                        result = shard_status_remote(
                            host, remote_root, verify=bool(args.verify)
                        )
                    if args.as_json:
                        print(catalog_to_json(result))
                    else:
                        print(format_shards_human(result))
                    return 0
                parser.error(f"unknown shards command {args.shards_command}")
                return 2
            if args.catalog_command == "dupes":
                return _run_catalog_dupes(args, db_path)
            parser.error(f"unknown catalog command {args.catalog_command}")
            return 2

        if args.command == "reclaim":
            # `approve` and `dry-run` do not read the catalog unless asked.
            db_for_reclaim = _catalog_db_path(args) if hasattr(args, "db") else None
            return _run_reclaim(args, db_for_reclaim)

        cfg = require_config()

        if args.command == "plex-spike":
            from . import plex_spike

            host = args.host or cfg.nas_host
            plex_url = (
                getattr(args, "plex_url", None)
                or os.environ.get("PLEX_URL")
                or plex_spike.DEFAULT_PLEX_URL
            )
            if args.plex_command == "setup":
                manifest = plex_spike.setup_tree(
                    host=host, spike_root=args.root, stage_dir=args.stage_dir
                )
                if args.manifest:
                    args.manifest.parent.mkdir(parents=True, exist_ok=True)
                    args.manifest.write_text(
                        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
                    )
                    manifest["manifest_path"] = str(args.manifest)
                if args.as_json:
                    print(catalog_to_json(manifest))
                else:
                    print(plex_spike.format_setup_human(manifest))
                    if args.manifest:
                        print(f"manifest: {args.manifest}")
                return 0
            if args.plex_command == "observe":
                evidence = plex_spike.observe(
                    host=host,
                    plex_url=plex_url,
                    spike_root=args.root,
                    timeout=args.timeout,
                    interval=args.interval,
                    out_path=args.out,
                    reuse=bool(args.reuse),
                )
                if args.as_json:
                    print(catalog_to_json(evidence))
                else:
                    print(plex_spike.format_evidence_human(evidence))
                    if args.out:
                        print(f"evidence: {args.out}")
                return 0
            if args.plex_command == "cleanup":
                report = plex_spike.cleanup(
                    host=host,
                    plex_url=plex_url,
                    spike_root=args.root,
                    report_path=args.report,
                )
                if args.as_json:
                    print(catalog_to_json(report))
                else:
                    print(plex_spike.format_cleanup_human(report))
                    if args.report:
                        print(f"report: {args.report}")
                return 0
            parser.error(f"unknown plex-spike command {args.plex_command}")
            return 2

        if args.command == "import":
            session = import_photos(
                cfg,
                args.path,
                name=args.name,
                shoot_date=args.date,
                limit=args.limit,
                correct_dt=args.correct_dt,
                prompt=not bool(args.yes),
                gps=args.gps,
                color_stock=args.color_stock,
            )
            print(f"Imported session: {session.path}")
            print(
                f"  raw={session.counts.get('raw')} "
                f"copied={session.counts.get('imported_copied')} "
                f"skipped={session.counts.get('imported_skipped')}"
            )
            backup = session.raw_backup or {}
            if backup.get("status") == "verified":
                print(
                    f"  raw backup: verified -> {backup.get('nas')} "
                    f"({backup.get('files')} files)"
                )
            elif backup.get("status") == "pending":
                print(
                    f"  raw backup: PENDING ({backup.get('error')}) — "
                    "run 'photo sync push' to finish",
                    file=sys.stderr,
                )
            elif backup.get("status") == "failed":
                print(
                    f"  raw backup: FAILED ({backup.get('error')}) — local raws left in place",
                    file=sys.stderr,
                )
            return 0

        if args.command == "web":
            from .web import run_web

            run_web(cfg, port=int(args.port))
            return 0

        if args.command == "sessionize-frames":
            from . import sessionize

            payload = sessionize.sessionize_frames(
                cfg,
                args.path,
                gap_minutes=args.gap_minutes,
                work_dir=args.work_dir,
                previews=not bool(args.no_previews),
                use_rt_fallback=not bool(args.no_rt_fallback),
            )
            if args.as_json:
                print(sessionize.to_json(payload))
            else:
                print(sessionize.format_frames_human(payload))
            return 0

        if args.command == "watch-cards":
            from . import watch_cards as watch_mod

            if args.watch:
                def _emit(res: dict) -> None:
                    if args.as_json:
                        print(json.dumps(res, indent=2))
                    elif res.get("message"):
                        print(res["message"], flush=True)

                watch_mod.watch_roots(
                    roots=args.root,
                    port=int(args.port),
                    state_dir=args.state_dir,
                    poll_seconds=args.poll_seconds,
                    open_browser=not bool(args.no_open),
                    max_polls=args.max_polls,
                    on_event=_emit,
                )
                return 0
            if args.path is None:
                parser.error("watch-cards needs a mount path or --watch")
            result = watch_mod.watch_cards(
                args.path,
                port=int(args.port),
                state_dir=args.state_dir,
                open_browser=not bool(args.no_open),
            )
            if args.as_json:
                print(json.dumps(result, indent=2))
            elif result.get("message"):
                print(result["message"])
            return 0

        if args.command == "acceptance":
            from . import acceptance

            sessions = [load_session(path) for path in args.session]
            report = acceptance.check_sessions(
                sessions,
                stage=args.stage,
                cfg=cfg,
                now=args.now,
                card=args.card,
            )
            if args.as_json:
                print(acceptance.to_json(report))
            else:
                print(acceptance.format_human(report))
            return 0 if report["ok"] else 1

        try:
            session = load_session(args.session)
        except FileNotFoundError:
            if args.command != "sync" or args.mode != "pull":
                raise
            session = local_session_for(args.session)

        if args.command == "proof":
            session = run_proof(
                cfg,
                session,
                selects_only=bool(args.selects_only),
                use_rt_fallback=not bool(args.no_rt_fallback),
            )
            print(
                f"Proofs: {session.counts.get('proof_neutral')} -> {session.proof_neutral_dir()}"
            )
            return 0

        if args.command == "grade":
            session = run_grade(
                cfg, session, stock=args.stock, color_stock=args.color_stock
            )
            if session.dual_variant():
                print(
                    f"Graded stock={session.stock} color={session.color_stock} "
                    f"targets={session.counts.get('grade_targets')} "
                    f"out mono={session.counts.get('graded_mono')} "
                    f"color={session.counts.get('graded_color')} -> "
                    f"{session.graded_variant_dir('mono')} + "
                    f"{session.graded_variant_dir('color')}"
                )
            else:
                print(
                    f"Graded stock={session.stock} "
                    f"targets={session.counts.get('grade_targets')} "
                    f"out={session.counts.get('graded')} -> {session.graded_dir()}"
                )
            return 0

        if args.command == "meta":
            session = run_meta(
                cfg,
                session,
                keywords=list(args.keywords or []),
                gps=args.gps,
                strip_gps=bool(args.strip_gps),
                time_shift=args.time_shift,
            )
            print(f"Tagged {session.counts.get('meta_tagged')} files")
            return 0

        if args.command == "export":
            session = run_export(cfg, session, pack=args.pack, strip=not args.no_strip)
            print(
                f"Export print={session.counts.get('export_print')} "
                f"web={session.counts.get('export_web')}"
            )
            if session.dual_variant():
                print(
                    f"  mono:  print={session.counts.get('export_print_mono')} "
                    f"web={session.counts.get('export_web_mono')}"
                )
                print(
                    f"  color: print={session.counts.get('export_print_color')} "
                    f"web={session.counts.get('export_web_color')}"
                )
            for kind in ("print", "web"):
                for directory in session.variant_dirs(kind).values():
                    print(f"  {directory}")
            return 0

        if args.command == "status":
            st = build_status(session, cfg=cfg)
            if args.as_json:
                print(to_json(st))
            else:
                print(format_human(st))
            return 0

        if args.command == "hygiene":
            changed = False
            if args.clear_cooling_off_days:
                session.cooling_off_days = None
                changed = True
            if args.cooling_off_days is not None:
                if args.cooling_off_days < 0:
                    print("error: --cooling-off-days cannot be negative", file=sys.stderr)
                    return 2
                session.cooling_off_days = int(args.cooling_off_days)
                changed = True
            if changed:
                save_session(session)
            report = hygiene(session, cfg=cfg)
            if args.as_json:
                print(catalog_to_json(report))
            else:
                print(format_hygiene_human(report))
            return 0

        if args.command == "purge":
            result = purge_rejected_masters(
                session,
                cfg=cfg,
                confirm=args.confirm,
                expected_images=args.expected_images,
                expected_files=args.expected_files,
                dry_run=bool(args.dry_run),
            )
            if args.as_json:
                print(catalog_to_json(result))
            else:
                print(format_purge_human(result))
            return 0

        if args.command == "sync":
            result = sync_session(
                session,
                mode=args.mode,
                dry_run=bool(args.dry_run),
                raws=bool(args.raws),
                host=args.host,
                remote_root=args.remote_root,
                root=args.root,
                cache=args.cache,
                cfg=cfg,
            )
            if args.as_json:
                print(catalog_to_json(result))
            else:
                print(format_sync_human(result))
            return 0 if result["ok"] else 1

        if args.command == "evict":
            from .backup import evict_local_raws

            result = evict_local_raws(
                session,
                cfg=cfg,
                root=args.root,
                host=args.host,
                remote_root=args.remote_root,
                dry_run=bool(args.dry_run),
            )
            if args.as_json:
                print(catalog_to_json(result))
            else:
                verb = "would evict" if result["dry_run"] else "evicted"
                print(
                    f"{verb}: files={result['files']} bytes={result['bytes']} "
                    f"log={result.get('log') or '—'}"
                )
            return 0

        parser.error(f"unknown command {args.command}")
        return 2
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
