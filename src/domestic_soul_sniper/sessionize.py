"""Sessionizer: split one parent folder into named sessions (GSD-300).

A human confirms the boundaries and the names. Nothing is imported until
``create_sessions`` runs. Two modes share one flag:

* ``copied``     — new-shoot mode. Each range goes through the existing
                   ``import_photos`` path: copy + rename + sha256 verify,
                   never modifies the source tree.
* ``referenced`` — backlog mode. Each range becomes a session that points at
                   the original files in place. The manifest records
                   ``source_mode: referenced`` and ``source_paths`` (frame
                   stem -> absolute original path). Nothing is copied and the
                   originals are never touched.

Frame numbers in a range are 0-based indexes into the capture-ordered frame
list returned by ``list_frames``; ``start`` and ``end`` are inclusive.
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from . import import_card
from .config import UserConfig
from .session import (
    SESSION_FILENAME,
    Session,
    _slugify,
    make_session_dir,
    save_session,
)

SOURCE_MODES = ("copied", "referenced")
DEFAULT_GAP_HOURS = 4.0
RANGE_NAMES = (
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa",
)


def _exiftool_for(cfg: UserConfig) -> str:
    exiftool = cfg.tools.get("exiftool") or shutil.which("exiftool")
    if not exiftool:
        raise RuntimeError("exiftool is required for sessionize")
    return exiftool


def list_frames(cfg: UserConfig, parent: Path) -> list[dict]:
    """Every RAF under ``parent`` in capture order. Read-only."""
    parent = Path(parent).expanduser().resolve()
    if not parent.is_dir():
        raise NotADirectoryError(f"not a folder: {parent}")
    rafs = import_card.list_source_rafs(parent)
    if not rafs:
        raise FileNotFoundError(f"No RAF files under {parent}")
    batch = import_card._exiftool_batch(rafs, _exiftool_for(cfg))
    rows: list[tuple[datetime, str, dict]] = []
    for p in rafs:
        meta = batch.get(str(p), {})
        dt = import_card._parse_dt(
            meta.get("DateTimeOriginal") or meta.get("CreateDate") or ""
        )
        if dt is None:
            dt = datetime.fromtimestamp(p.stat().st_mtime)
        rel = str(p.relative_to(parent))
        rows.append((
            dt,
            rel,
            {
                "name": p.name,
                "stem": p.stem,
                "relative_path": rel,
                "dt": dt.isoformat(timespec="seconds"),
                "camera": import_card._camera_token(meta.get("Model")),
            },
        ))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [row for _, _, row in rows]


def _default_name(index: int) -> str:
    if index < len(RANGE_NAMES):
        return RANGE_NAMES[index]
    return f"range-{index + 1}"


def proposed_ranges(frames: list[dict], gap_hours: float = DEFAULT_GAP_HOURS) -> list[dict]:
    """Propose split markers wherever the gap between frames exceeds ``gap_hours``."""
    if not frames:
        return []
    dts = [datetime.fromisoformat(str(f["dt"])) for f in frames]
    bounds = [0]
    for i in range(1, len(dts)):
        if (dts[i] - dts[i - 1]) > timedelta(hours=gap_hours):
            bounds.append(i)
    bounds.append(len(frames))
    out = []
    for n in range(len(bounds) - 1):
        out.append({
            "start": bounds[n],
            "end": bounds[n + 1] - 1,
            "name": _default_name(n),
        })
    return out


def normalize_ranges(frames: list[dict], ranges: list[dict]) -> list[dict]:
    """Validate human-confirmed ranges. Returns the plan with counts and spans."""
    if not isinstance(ranges, list) or not ranges:
        raise ValueError("at least one range is required")
    total = len(frames)
    out: list[dict] = []
    seen: set[str] = set()
    prev_end = -1
    for raw in ranges:
        if not isinstance(raw, dict):
            raise TypeError("each range needs start, end and name")
        start_raw = raw.get("start")
        end_raw = raw.get("end")
        if start_raw is None or end_raw is None:
            raise ValueError("missing start or end")
        if (
            isinstance(start_raw, bool)
            or isinstance(end_raw, bool)
            or not isinstance(start_raw, int)
            or not isinstance(end_raw, int)
        ):
            raise TypeError("each range needs whole numbers for start and end")
        start = start_raw
        end = end_raw
        if start < 0 or end < start or end >= total:
            raise ValueError(f"range {start}-{end} is outside the folder (frames 0-{total - 1})")
        if start <= prev_end:
            raise ValueError(f"range {start}-{end} overlaps or is out of order")
        prev_end = end
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError(f"range {start}-{end} needs a name")
        slug = _slugify(name)
        if slug in seen:
            raise ValueError(f"two ranges use the name {name!r}")
        seen.add(slug)
        picked = frames[start:end + 1]
        out.append({
            "start": start,
            "end": end,
            "name": name,
            "slug": slug,
            "count": len(picked),
            "first_dt": picked[0]["dt"],
            "last_dt": picked[-1]["dt"],
            "date": str(picked[0]["dt"])[:10],
            "frames": picked,
        })
    return out


def _check_unique_basenames(frames: list[dict]) -> None:
    seen: dict[str, int] = {}
    for f in frames:
        seen[f["name"]] = seen.get(f["name"], 0) + 1
    dupes = sorted(name for name, n in seen.items() if n > 1)
    if dupes:
        raise ValueError(
            "duplicate filenames under this folder; split by folder instead: "
            + ", ".join(dupes)
        )


def _create_referenced(cfg: UserConfig, parent: Path, plan: dict) -> Session:
    shoot_date = date.fromisoformat(plan["date"])
    root = make_session_dir(cfg.archive_path(), shoot_date, plan["slug"])
    session = Session(
        name=plan["slug"],
        date=plan["date"],
        path=str(root),
        camera="X-E3",
        stock=cfg.default_stock or "acros",
        source=str(parent),
        source_mode="referenced",
        source_paths={
            f["stem"]: str((parent / f["relative_path"]).resolve())
            for f in plan["frames"]
        },
        original_first_dt=plan["first_dt"],
        corrected_first_dt=plan["first_dt"],
    )
    session.ensure_dirs()
    session.counts = {
        "raw": plan["count"],
        "imported_copied": 0,
        "imported_skipped": 0,
        "referenced": plan["count"],
    }
    session.stages.imported = True
    save_session(session)
    lines = [
        f"REFERENCED {f['relative_path']} -> {session.source_paths[f['stem']]}"
        for f in plan["frames"]
    ]
    (session.logs_dir() / "import.log").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return session


def create_sessions(
    cfg: UserConfig,
    parent: Path,
    ranges: list[dict],
    *,
    mode: str = "copied",
    progress: Callable[[int, int, str], None] | None = None,
) -> list[Session]:
    """Create every confirmed range as its own session in one pass."""
    if mode not in SOURCE_MODES:
        raise ValueError(f"mode must be one of {', '.join(SOURCE_MODES)}")
    parent = Path(parent).expanduser().resolve()
    if not parent.is_dir():
        raise NotADirectoryError(f"not a folder: {parent}")
    frames = list_frames(cfg, parent)
    _check_unique_basenames(frames)
    plan = normalize_ranges(frames, ranges)

    # Refuse before writing anything: destination outside the source tree and
    # no session of that name already there.
    for item in plan:
        candidate = (
            cfg.archive_path() / f"{item['date'][:4]}" / f"{item['date']}-{item['slug']}"
        )
        import_card.ensure_dest_outside_source(parent, candidate)
        if (candidate / SESSION_FILENAME).is_file():
            raise FileExistsError(f"session already exists: {candidate}")

    total = len(plan)
    created: list[Session] = []
    for index, item in enumerate(plan, 1):
        if progress:
            progress(index - 1, total, f"creating {item['slug']}")
        if mode == "copied":
            session = import_card.import_photos(
                cfg,
                parent,
                name=item["slug"],
                shoot_date=date.fromisoformat(item["date"]),
                prompt=False,
                only_basenames=[f["name"] for f in item["frames"]],
            )
            session.source_mode = "copied"
            session.source_paths = {}
            save_session(session)
        else:
            session = _create_referenced(cfg, parent, item)
        created.append(session)
        if progress:
            progress(index, total, f"{session.name}: {item['count']} frames")
    return created


def thumb_cache_dir() -> Path:
    return (
        Path.home() / ".local" / "share" / "domestic-soul-sniper" / "sessionize-thumbs"
    )


def thumb_for(cfg: UserConfig, parent: Path, relative_path: str) -> Path | None:
    """Small JPEG preview for one frame, cached next to the catalog data.

    Extracts the camera's embedded preview with exiftool (read-only). Returns
    None when there is no preview for that file.
    """
    from .proof import extract_previews

    parent = Path(parent).expanduser().resolve()
    src = (parent / relative_path).resolve()
    try:
        src.relative_to(parent)
    except ValueError:
        return None
    if not src.is_file():
        return None
    stat = src.stat()
    key = hashlib.sha1(
        f"{src}|{stat.st_mtime_ns}|{stat.st_size}".encode()
    ).hexdigest()[:20]
    cache = thumb_cache_dir()
    cached = cache / f"{key}.jpg"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached
    work = cache / f"work-{key}"
    work.mkdir(parents=True, exist_ok=True)
    exiftool = cfg.tools.get("exiftool") or shutil.which("exiftool")
    produced, _missing = extract_previews([src], work, exiftool=exiftool)
    if not produced:
        shutil.rmtree(work, ignore_errors=True)
        return None
    cached.parent.mkdir(parents=True, exist_ok=True)
    produced[0].replace(cached)
    shutil.rmtree(work, ignore_errors=True)
    return cached
