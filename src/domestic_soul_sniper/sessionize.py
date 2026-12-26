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

The shared backend (GSD-299) is the ordered frame list and the ranked
time-gap proposals:

* ``build_frame_list`` walks a folder read-only and returns one record per
  still frame — RAF, CR2, NEF and JPG, any letter case — with the best
  capture datetime and where it came from (``exif`` / ``filename`` /
  ``copy``), size, format, frame class (``raw`` / ``jpg``) and camera.
* ``extract_frame_previews`` pulls one embedded preview per frame into a
  work/cache folder outside the source tree and records its pixel size. A
  frame with no preview is recorded as ``preview: null`` plus a warning; it
  never fails the run. RawTherapee is used only where the proof flow already
  uses it (raws with no embedded preview), and only when it is installed.
* ``time_gaps`` measures every pair of neighbouring frames, largest first;
  ``split_proposals`` marks the gaps above ``gap_minutes`` (default 90,
  configurable). Nothing is split without a human confirming.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from . import import_card, proof
from .config import UserConfig
from .paths import DEFAULT_SESSIONIZE_WORK, recipe_pp3
from .session import (
    SESSION_FILENAME,
    Session,
    _slugify,
    make_session_dir,
    save_session,
)

SOURCE_MODES = ("copied", "referenced")
#: Default split threshold in minutes (GSD-299). A lunch break or a drive sits
#: at roughly this scale; the camera has no GPS, so elapsed time is the only
#: grouping signal. Override per run (--gap-minutes) or in config.
DEFAULT_GAP_MINUTES = 90.0
#: The GSD-300 page used 4 hours. GSD-299 moved it to 90 minutes on purpose so
#: the page and the backend share one rule (see docs/gsd-300-sessionizer.md).
DEFAULT_GAP_HOURS = DEFAULT_GAP_MINUTES / 60.0

#: Still-frame extensions, any letter case -> format label.
STILL_FORMATS = {
    ".raf": "RAF",
    ".cr2": "CR2",
    ".nef": "NEF",
    ".jpg": "JPG",
    ".jpeg": "JPG",
}
RAW_FORMATS = frozenset({"RAF", "CR2", "NEF"})
ALL_FORMATS = ("RAF", "CR2", "NEF", "JPG")
RANGE_NAMES = (
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa",
)

#: Filename capture stamps: our own archive names (20260813_090000) and the
#: common camera form (20260813-090000).
FILENAME_DT_RE = re.compile(
    r"(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})[_-]?(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})"
)


def _find_tool(cfg: UserConfig, name: str) -> str | None:
    """Configured tool path, else a PATH lookup. None when it is not there."""
    return cfg.tools.get(name) or shutil.which(name)


def _batch_meta(cfg: UserConfig, paths: list[Path]) -> dict[str, dict]:
    """One exiftool spawn for every path. Missing exiftool = no tags, no crash."""
    if not paths:
        return {}
    exiftool = _find_tool(cfg, "exiftool")
    if not exiftool:
        return {}
    return import_card._exiftool_batch(paths, exiftool)


def capture_datetime(path: Path, meta: dict) -> tuple[datetime, str]:
    """Best-available capture datetime plus where it came from.

    Source is ``exif`` (camera notes), else ``filename`` (a dated name), else
    ``copy`` (the file's modified time, which is when it was copied).
    """
    for key in ("DateTimeOriginal", "CreateDate"):
        dt = import_card._parse_dt(meta.get(key) or "")
        if dt is not None:
            return dt, "exif"
    match = FILENAME_DT_RE.search(path.stem)
    if match:
        try:
            return (
                datetime(
                    year=int(match.group("y")),
                    month=int(match.group("m")),
                    day=int(match.group("d")),
                    hour=int(match.group("H")),
                    minute=int(match.group("M")),
                    second=int(match.group("S")),
                ),
                "filename",
            )
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime), "copy"


def list_source_frames(source: Path) -> list[Path]:
    """Every still frame under ``source`` (RAF/CR2/NEF/JPG, any case).

    Strictly read-only: directory walk and name check only.
    """
    source = source.expanduser().resolve()
    if not source.is_dir():
        raise NotADirectoryError(f"not a folder: {source}")
    files = [
        p
        for p in source.rglob("*")
        if p.is_file() and p.suffix.lower() in STILL_FORMATS
    ]
    return sorted(files, key=lambda p: (p.name.lower(), str(p)))


def build_frame_list(
    cfg: UserConfig, parent: Path, formats: tuple[str, ...] = ALL_FORMATS
) -> list[dict]:
    """Ordered frame records for one folder. Read-only.

    One record per still frame, sorted by capture time then relative path:
    name, stem, relative_path, source_path, dt, dt_source, size_bytes, format,
    frame_class (raw/jpg), camera, index.
    """
    parent = Path(parent).expanduser().resolve()
    if not parent.is_dir():
        raise NotADirectoryError(f"not a folder: {parent}")
    want = {f.upper() for f in formats}
    paths = [
        p
        for p in list_source_frames(parent)
        if STILL_FORMATS[p.suffix.lower()] in want
    ]
    if not paths:
        raise FileNotFoundError(
            f"No still frames ({'/'.join(sorted(want))}) under {parent}"
        )
    batch = _batch_meta(cfg, paths)
    rows: list[tuple[datetime, str, dict]] = []
    for p in paths:
        meta = batch.get(str(p), {})
        dt, dt_source = capture_datetime(p, meta)
        fmt = STILL_FORMATS[p.suffix.lower()]
        rel = str(p.relative_to(parent))
        rows.append((
            dt,
            rel,
            {
                "name": p.name,
                "stem": p.stem,
                "relative_path": rel,
                "source_path": str(p),
                "dt": dt.isoformat(timespec="seconds"),
                "dt_source": dt_source,
                "size_bytes": p.stat().st_size,
                "format": fmt,
                "frame_class": "raw" if fmt in RAW_FORMATS else "jpg",
                "camera": import_card._camera_token(meta.get("Model")),
            },
        ))
    rows.sort(key=lambda r: (r[0], r[1]))
    frames = [row for _, _, row in rows]
    for index, frame in enumerate(frames):
        frame["index"] = index
    return frames


def list_frames(cfg: UserConfig, parent: Path) -> list[dict]:
    """Every still frame under ``parent`` in capture order (GSD-333).

    One list for the page, the create path and the CLI: RAF, CR2, NEF and JPG,
    any letter case (``build_frame_list``). The GSD-300 page used to be RAF
    only, which rejected every JPG card the GSD-299 backend already handled.
    """
    return build_frame_list(cfg, parent)


def _catalog_frame_dicts(
    cfg: UserConfig, source: str, rows: list[dict]
) -> list[dict]:
    """Map catalog rows to build_frame_list-shaped frame records."""
    from .catalog import catalog_source_roots

    root = catalog_source_roots(cfg.catalog_path).get(source, "")
    frames: list[dict] = []
    for row in rows:
        rel = str(row["relative_path"])
        name = str(row.get("filename") or Path(rel).name)
        frames.append({
            "name": name,
            "stem": Path(name).stem,
            "relative_path": rel,
            "source_path": str(Path(root) / rel) if root else rel,
            "dt": row.get("dt") or "",
            "dt_source": row.get("date_source") or "",
            "size_bytes": int(row.get("size_bytes") or 0),
            "format": str(row.get("extension") or Path(name).suffix.lstrip(".")).upper(),
            "frame_class": str(row.get("frame_class") or ""),
            "camera": "",
            "source": source,
        })
    for index, frame in enumerate(frames):
        frame["index"] = index
    return frames


def list_catalog_frames(
    cfg: UserConfig, source: str, prefix: str = ""
) -> list[dict]:
    """Catalog-backed frame list for one source + folder prefix.

    Same record shape as ``build_frame_list`` (name/stem/relative_path/dt/
    size_bytes/...), but read from the catalog instead of walking a folder:
    the web server often runs where the scanned root (e.g. a NAS path) is
    not a local directory, so the filesystem listing cannot work there.
    ``relative_path`` stays the *catalog* relative path; ``source_path`` is
    the recorded absolute original (root + relative path).
    """
    from .catalog import catalog_still_frames

    rows = catalog_still_frames(cfg.catalog_path, source=source, prefix=prefix)
    if not rows:
        raise FileNotFoundError(
            f"no catalog still frames under {source}:{prefix}"
        )
    return _catalog_frame_dicts(cfg, source, rows)


def list_catalog_frames_for_paths(
    cfg: UserConfig, source: str, relative_paths: list[str]
) -> list[dict]:
    """Exactly the named catalog stills (capture order), for explicit
    selection session creation — no folder listing, no ranges involved.
    """
    from .catalog import catalog_frames_for_paths

    rows = catalog_frames_for_paths(
        cfg.catalog_path, source=source, relative_paths=relative_paths
    )
    return _catalog_frame_dicts(cfg, source, rows)


def _fetch_catalog_file(
    cfg: UserConfig, source_root: str, rel: str, dest: Path
) -> None:
    """Copy one catalog original (local file or read-only SSH pull) to dest."""
    from . import thumbs

    dest.parent.mkdir(parents=True, exist_ok=True)
    local = thumbs._local_source_file(source_root, rel) if source_root else None
    if local is not None:
        shutil.copy2(local, dest)
        return
    thumbs._remote_fetch(
        cfg.nas_host, f"{source_root}/{rel}", dest, timeout=300.0
    )


def _fill_catalog_proofs(
    cfg: UserConfig, session: Session, source: str, frames: list[dict]
) -> int:
    """Fill proof JPEGs for copied catalog frames the RAF proof path skips
    (HEIC/JPG stills have no embedded-preview extraction in ``run_proof``,
    and HEIC-only sessions make it refuse outright).  Uses the catalog
    thumbnail pipeline, which already decodes HEIC via ffmpeg.  Returns
    how many proof files were written.
    """
    from . import thumbs

    proof_dir = session.proof_neutral_dir()
    proof_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for frame in frames:
        stem = Path(frame["name"]).stem
        if (proof_dir / f"{stem}.jpg").exists() or (proof_dir / f"{stem}.JPG").exists():
            continue
        try:
            result = thumbs.thumb_for(
                cfg, source, frame["relative_path"], edge=thumbs.LARGE_EDGE
            )
        except Exception:  # noqa: BLE001 — proof fill is best-effort here
            continue
        if result.get("placeholder"):
            continue
        (proof_dir / f"{stem}.jpg").write_bytes(result["body"])
        written += 1
    return written


def _create_copied_from_catalog(
    cfg: UserConfig, source_root: str, item: dict, source_label: str, source: str = ""
) -> Session:
    """Copied-mode twin of ``_create_referenced`` for catalog frames."""
    from .grade import validate_color_stock

    shoot_date = date.fromisoformat(item["date"])
    root = make_session_dir(cfg.archive_path(), shoot_date, item["slug"])
    session = Session(
        name=item["slug"],
        date=item["date"],
        path=str(root),
        camera="X-E3",
        stock=cfg.default_stock or "acros",
        color_stock=validate_color_stock(cfg.color_stock),
        source=source_label,
        source_mode="copied",
        original_first_dt=item["first_dt"],
        corrected_first_dt=item["first_dt"],
    )
    session.ensure_dirs()
    for frame in item["frames"]:
        _fetch_catalog_file(
            cfg, source_root, frame["relative_path"], session.raw_dir() / frame["name"]
        )
    session.counts = {
        "raw": item["count"],
        "imported_copied": item["count"],
        "imported_skipped": 0,
        "referenced": 0,
    }
    session.stages.imported = True
    save_session(session)
    # The RAF proof path is for camera raws; HEIC/JPG stills get their
    # proofs from the catalog thumbnail fill below (list_raws now also
    # lists phone stills, hence the explicit raw-suffix check).
    if any(
        p.is_file() and p.suffix.upper() in {".RAF", ".CR2", ".NEF"}
        for p in session.raw_dir().iterdir()
    ):
        session = proof.run_proof(cfg, session)
    if source:
        _fill_catalog_proofs(cfg, session, source, item["frames"])
        if not session.stages.proofed and list(
            session.proof_neutral_dir().glob("*.jpg")
        ):
            session.stages.proofed = True
            save_session(session)
    _log_seed_marks(
        session,
        seed_session_marks(cfg, session, Path(source_root), item["frames"]),
    )
    return session


def create_sessions_from_catalog(
    cfg: UserConfig,
    source: str,
    prefix: str,
    ranges: list[dict],
    *,
    mode: str = "copied",
    progress: Callable[[int, int, str], None] | None = None,
) -> list[Session]:
    """Create sessions from catalog frames (the sessionizer's catalog mode).

    Ranges index into ``list_catalog_frames(cfg, source, prefix)`` exactly
    as in ``create_sessions``; copied ranges fetch each original (locally
    or over read-only SSH) into the new session and proof it, referenced
    ranges point at the recorded originals in place.
    """
    if mode not in SOURCE_MODES:
        raise ValueError(f"mode must be one of {', '.join(SOURCE_MODES)}")
    from .catalog import catalog_source_roots

    root_str = catalog_source_roots(cfg.catalog_path).get(source, "")
    if not root_str:
        raise ValueError(f"unknown catalog source: {source}")
    root_path = Path(root_str)
    frames = list_catalog_frames(cfg, source, prefix)
    _check_unique_basenames(frames)
    plan = normalize_ranges(frames, ranges)
    for item in plan:
        candidate = (
            cfg.archive_path() / f"{item['date'][:4]}" / f"{item['date']}-{item['slug']}"
        )
        import_card.ensure_dest_outside_source(root_path, candidate)
        if (candidate / SESSION_FILENAME).is_file():
            raise FileExistsError(f"session already exists: {candidate}")
    source_label = f"{root_str}/{prefix}" if prefix else root_str
    total = len(plan)
    created: list[Session] = []
    for index, item in enumerate(plan, 1):
        if progress:
            progress(index - 1, total, f"creating {item['slug']}")
        if mode == "referenced":
            session = _create_referenced(cfg, root_path, item)
        else:
            session = _create_copied_from_catalog(
                cfg, root_str, item, source_label, source=source
            )
        created.append(session)
        if progress:
            progress(index, total, f"{session.name}: {item['count']} frames")
    return created


def create_session_from_frames(
    cfg: UserConfig,
    source: str,
    relative_paths: list[str],
    name: str,
    *,
    mode: str = "copied",
    progress: Callable[[int, int, str], None] | None = None,
) -> Session:
    """Create one session from an explicit list of catalog frames.

    The selection is the input — frames need not be contiguous in any
    folder listing.  They are ordered by capture time for the new session.
    """
    if mode not in SOURCE_MODES:
        raise ValueError(f"mode must be one of {', '.join(SOURCE_MODES)}")
    name = str(name or "").strip()
    if not name:
        raise ValueError("session needs a name")
    from .catalog import catalog_source_roots

    root_str = catalog_source_roots(cfg.catalog_path).get(source, "")
    if not root_str:
        raise ValueError(f"unknown catalog source: {source}")
    root_path = Path(root_str)
    frames = list_catalog_frames_for_paths(cfg, source, relative_paths)
    _check_unique_basenames(frames)
    slug = _slugify(name)
    item = {
        "start": 0,
        "end": len(frames) - 1,
        "name": name,
        "slug": slug,
        "count": len(frames),
        "first_dt": frames[0]["dt"],
        "last_dt": frames[-1]["dt"],
        "date": str(frames[0]["dt"])[:10],
        "frames": frames,
    }
    candidate = (
        cfg.archive_path() / f"{item['date'][:4]}" / f"{item['date']}-{slug}"
    )
    import_card.ensure_dest_outside_source(root_path, candidate)
    if (candidate / SESSION_FILENAME).is_file():
        raise FileExistsError(f"session already exists: {candidate}")
    if progress:
        progress(0, 1, f"creating {slug}")
    if mode == "referenced":
        session = _create_referenced(cfg, root_path, item)
    else:
        session = _create_copied_from_catalog(
            cfg, root_str, item, root_str, source=source
        )
    if progress:
        progress(1, 1, f"{session.name}: {item['count']} frames")
    return session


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


# ---------------------------------------------------------------------------
# GSD-299: embedded previews per frame, ranked time gaps, split proposals
# ---------------------------------------------------------------------------


def resolve_gap_minutes(cfg: UserConfig, value: object = None) -> float:
    """Split threshold in minutes: explicit value, else config, else 90."""
    if value is None or value == "":
        value = getattr(cfg, "sessionize_gap_minutes", None)
    if value is None or value == "":
        value = DEFAULT_GAP_MINUTES
    try:
        minutes = float(str(value))
    except (TypeError, ValueError) as e:
        raise ValueError(f"gap minutes must be a number, got {value!r}") from e
    if minutes <= 0:
        raise ValueError("gap minutes must be greater than zero")
    return minutes


def default_work_dir(parent: Path) -> Path:
    """Cache folder for one source folder's previews (outside the source)."""
    resolved = Path(parent).expanduser().resolve()
    key = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:12]
    return DEFAULT_SESSIONIZE_WORK / key


def _run_extract(
    paths: list[Path], stage: Path, exiftool: str, tag: str
) -> dict[Path, Path]:
    """One batch extract_previews call into a clean stage folder."""
    if not paths:
        return {}
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    produced, _missing = proof.extract_previews(paths, stage, exiftool=exiftool, tag=tag)
    by_stem = {p.stem: p for p in produced}
    return {p: by_stem[p.stem] for p in paths if p.stem in by_stem}


def _extract_with_tag(
    paths: list[Path], stage_root: Path, exiftool: str, tag: str
) -> dict[Path, Path]:
    """Extract one embedded tag from every path.

    exiftool names output ``<stem>.jpg``, so two frames that share a stem
    (a RAW+JPG pair, say) are extracted one at a time in their own stage.
    """
    by_stem: dict[str, list[Path]] = {}
    for p in paths:
        by_stem.setdefault(p.stem, []).append(p)
    singles = [group[0] for group in by_stem.values() if len(group) == 1]
    dupes = [p for group in by_stem.values() if len(group) > 1 for p in group]
    out = _run_extract(singles, stage_root, exiftool, tag)
    for n, p in enumerate(dupes):
        out.update(_run_extract([p], stage_root / f"dup-{n}", exiftool, tag))
    return out


def extract_frame_previews(
    cfg: UserConfig,
    frames: list[dict],
    preview_dir: Path,
    *,
    use_rt_fallback: bool = True,
    progress: Callable[[int, int, str], None] | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Add a ``preview`` record to every frame. Writes only under preview_dir.

    Order of preference:
      1. JPG frames — the file itself is the preview (copied into the cache).
      2. Embedded ``PreviewImage`` (RAF, CR2, NEF).
      3. Embedded ``JpgFromRaw`` (some NEF/CR2 files have no PreviewImage).
      4. RawTherapee, for raws still missing — same recipe the proof flow uses.
      5. None: ``preview: null`` plus a warning. Never a failed run.
    """
    warn = warnings if warnings is not None else []
    preview_dir.mkdir(parents=True, exist_ok=True)
    # One staging folder per run, so two web requests for the same source
    # folder never share a staging folder and clash. Removed at the end.
    run_stage = Path(tempfile.mkdtemp(prefix="_stage-", dir=preview_dir))
    exiftool = _find_tool(cfg, "exiftool")
    raw_frames = [f for f in frames if f["frame_class"] == "raw"]
    jpg_frames = [f for f in frames if f["frame_class"] != "raw"]
    total = len(frames)
    done = 0
    if progress:
        progress(0, total, "extracting previews")

    for f in jpg_frames:
        target = preview_dir / f"{f['index']:04d}_{f['stem']}.jpg"
        tmp = run_stage / f"{f['index']:04d}_{f['stem']}.jpg"
        try:
            shutil.copyfile(f["source_path"], tmp)
            tmp.replace(target)
        except OSError as e:
            warn.append(f"no preview for {f['name']}: {e}")
            f["preview"] = None
        else:
            dims = proof.jpeg_dimensions(target) or (None, None)
            f["preview"] = {
                "path": str(target),
                "width": dims[0],
                "height": dims[1],
                "method": "jpg",
            }
        done += 1
        if progress:
            progress(done, total, "extracting previews")

    staged: dict[Path, tuple[Path, str]] = {}
    if raw_frames and exiftool:
        paths = [Path(f["source_path"]) for f in raw_frames]
        stage = run_stage
        for p, hit in _extract_with_tag(
            paths, stage / "previewimage", exiftool, "PreviewImage"
        ).items():
            staged[p] = (hit, "embedded")
        missing = [p for p in paths if p not in staged]
        if missing:
            for p, hit in _extract_with_tag(
                missing, stage / "jpgfromraw", exiftool, "JpgFromRaw"
            ).items():
                staged[p] = (hit, "jpg-from-raw")

    still_missing = [
        Path(f["source_path"]) for f in raw_frames
        if Path(f["source_path"]) not in staged
    ]
    if still_missing and use_rt_fallback:
        rt_cli = _find_tool(cfg, "rawtherapee-cli")
        if rt_cli:
            from .engines import rawtherapee as rt

            rt_out = run_stage / "rt"
            shutil.rmtree(rt_out, ignore_errors=True)
            rt_out.mkdir(parents=True, exist_ok=True)
            produced_rt: list[Path] = []
            try:
                produced_rt = rt.process(
                    inputs=still_missing,
                    output_dir=rt_out,
                    pp3_files=[recipe_pp3("base-neutral-xe3")],
                    cli=rt_cli,
                    jpeg_quality=85,
                    fast=True,
                )
            except (rt.RawTherapeeError, OSError, FileNotFoundError) as e:
                warn.append(f"rawtherapee fallback failed: {e}")
            by_stem = {Path(p).stem: Path(p) for p in produced_rt}
            for p in still_missing:
                hit = by_stem.get(p.stem)
                if hit is not None and hit.is_file():
                    staged[p] = (hit, "rt-fallback")

    for f in raw_frames:
        src = Path(f["source_path"])
        got = staged.get(src)
        if got is None:
            f["preview"] = None
            warn.append(f"no preview for {f['name']} ({f['relative_path']})")
        else:
            hit, method = got
            target = preview_dir / f"{f['index']:04d}_{f['stem']}.jpg"
            try:
                shutil.move(str(hit), str(target))
            except OSError as e:
                # One failed move warns and the run keeps going.
                f["preview"] = None
                warn.append(f"no preview for {f['name']} ({f['relative_path']}): {e}")
            else:
                dims = proof.jpeg_dimensions(target) or (None, None)
                f["preview"] = {
                    "path": str(target),
                    "width": dims[0],
                    "height": dims[1],
                    "method": method,
                }
        done += 1
        if progress:
            progress(done, total, "extracting previews")
    shutil.rmtree(run_stage, ignore_errors=True)
    return frames


def time_gaps(
    frames: list[dict], gap_minutes: float = DEFAULT_GAP_MINUTES
) -> list[dict]:
    """Time between every pair of neighbouring frames, largest gap first.

    ``above_threshold`` is true only when the gap is strictly greater than
    ``gap_minutes`` (a gap of exactly the threshold is not a split).
    """
    threshold_seconds = float(gap_minutes) * 60.0
    gaps: list[dict] = []
    for i in range(len(frames) - 1):
        a, b = frames[i], frames[i + 1]
        seconds = int(
            (datetime.fromisoformat(str(b["dt"])) - datetime.fromisoformat(str(a["dt"])))
            .total_seconds()
        )
        gaps.append({
            "after_index": i,
            "split_index": i + 1,
            "after_dt": a["dt"],
            "before_dt": b["dt"],
            "gap_seconds": seconds,
            "gap_minutes": round(seconds / 60.0, 2),
            "above_threshold": seconds > threshold_seconds,
        })
    gaps.sort(key=lambda g: (-g["gap_seconds"], g["split_index"]))
    for rank, gap in enumerate(gaps, start=1):
        gap["rank"] = rank
    return gaps


def split_proposals(
    frames: list[dict], gap_minutes: float = DEFAULT_GAP_MINUTES
) -> list[dict]:
    """The gaps above the threshold, largest first. Proposals only — no split."""
    gaps = time_gaps(frames, gap_minutes)
    return [
        dict(gap, rank=rank)
        for rank, gap in enumerate(
            (g for g in gaps if g["above_threshold"]), start=1
        )
    ]


def _refuse_inside_source(parent: Path, work: Path) -> None:
    if work == parent or work.is_relative_to(parent):
        raise ValueError(
            "work dir must be outside the read-only source folder: "
            f"source={parent}, work={work}"
        )


def sessionize_frames(
    cfg: UserConfig,
    parent: Path,
    *,
    gap_minutes: float | None = None,
    work_dir: Path | None = None,
    previews: bool = True,
    use_rt_fallback: bool = True,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """The GSD-299 backend payload for one folder. Read-only on the source.

    Returns ordered frames, every gap ranked largest first, the split
    proposals above the threshold, and counts. Nothing is split: a human
    confirms the boundaries.
    """
    parent = Path(parent).expanduser().resolve()
    if not parent.is_dir():
        raise NotADirectoryError(f"not a folder: {parent}")
    minutes = resolve_gap_minutes(cfg, gap_minutes)
    work = (
        Path(work_dir).expanduser().resolve()
        if work_dir is not None
        else default_work_dir(parent)
    )
    _refuse_inside_source(parent, work)
    preview_dir = work / "previews"

    frames = build_frame_list(cfg, parent)
    warnings: list[str] = []
    if previews:
        extract_frame_previews(
            cfg,
            frames,
            preview_dir,
            use_rt_fallback=use_rt_fallback,
            progress=progress,
            warnings=warnings,
        )
    else:
        for frame in frames:
            frame["preview"] = None
    gaps = time_gaps(frames, minutes)
    proposals = split_proposals(frames, minutes)
    return {
        "source": str(parent),
        "count": len(frames),
        "gap_minutes": minutes,
        "threshold_seconds": int(minutes * 60),
        "work_dir": str(work),
        "preview_dir": str(preview_dir),
        "frames": frames,
        "gaps": gaps,
        "proposals": proposals,
        "counts": {
            "frames": len(frames),
            "previews": sum(1 for f in frames if f["preview"]),
            "no_preview": sum(1 for f in frames if not f["preview"]),
            "gaps": len(gaps),
            "proposals": len(proposals),
        },
        "warnings": warnings,
        "auto_split": False,
    }


def to_json(payload: dict) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


def format_frames_human(payload: dict) -> str:
    """Plain-text view of the same payload the JSON verb prints."""
    frames = payload.get("frames", [])
    counts = payload.get("counts", {})
    by_format: dict[str, int] = {}
    for f in frames:
        by_format[f.get("format", "?")] = by_format.get(f.get("format", "?"), 0) + 1
    fmt_line = " ".join(f"{k}={v}" for k, v in sorted(by_format.items()))
    lines = [
        f"{payload.get('count', len(frames))} frames in {payload.get('source', '')}"
        + (f" ({fmt_line})" if fmt_line else ""),
        (
            f"  previews: {counts.get('previews', 0)}  no preview: "
            f"{counts.get('no_preview', 0)}  split gap: {payload.get('gap_minutes')} min"
            f"  work dir: {payload.get('work_dir', '')}"
        ),
    ]
    for f in frames:
        pv = f.get("preview")
        pv_text = (
            f"preview {pv['width']}x{pv['height']} ({pv['method']})"
            if pv
            else "no preview"
        )
        lines.append(
            f"  {f['index']:>3}  {f['dt'].replace('T', ' ')}  {f['dt_source']:<8}  "
            f"{f['size_bytes']:>10}  {f['format']:<4}  {f['relative_path']}  {pv_text}"
        )
    gaps = payload.get("gaps", [])
    if gaps:
        lines.append("gaps (largest first):")
        for g in gaps:
            mark = "  PROPOSED SPLIT" if g["above_threshold"] else ""
            lines.append(
                f"  #{g['rank']:<2} split after frame {g['after_index']}: "
                f"{g['gap_seconds']}s ({g['gap_minutes']} min) "
                f"{g['after_dt'].replace('T', ' ')} -> "
                f"{g['before_dt'].replace('T', ' ')}{mark}"
            )
    warnings = payload.get("warnings") or []
    for w in warnings:
        lines.append(f"warning: {w}")
    return "\n".join(lines)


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


def _existing_mark_stems(session: Session) -> set[str]:
    """Marker stems already in the session's selects/ and rejects/ folders."""
    stems: set[str] = set()
    for folder in (session.selects_dir(), session.rejects_dir()):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.name.startswith("."):
                continue
            if p.is_file() or p.is_symlink():
                stems.add(Path(p.name).stem)
    return stems


def _mark_matches(stem: str, marks: set[str]) -> bool:
    """Same rule the cull UI uses: exact stem or a suffix match."""
    return any(stem == m or stem.endswith(m) for m in marks)


def _session_stems(session: Session) -> dict[str, str]:
    """Map each frame's source stem to the stem the session knows it by.

    Copied sessions rename raws (``YYYYMMDD_HHMMSS_CAM_DSCF7001``), referenced
    sessions keep the original stem.  Built once, so seeding stays linear.
    """
    out: dict[str, str] = {}
    for raw in session.list_raws():
        stem = raw.stem
        out.setdefault(stem, stem)
        parts = stem.split("_")
        if len(parts) > 1:
            out.setdefault(parts[-1], stem)
            # A de-duped copy ends with "_2", so the original stem sits one
            # part further back.
            if parts[-1].isdigit() and len(parts) > 2:
                out.setdefault(parts[-2], stem)
    return out


def _session_stem_for(frame: dict, known: dict[str, str]) -> str:
    """Stem the new session knows this frame by: the renamed copy or original."""
    original = Path(str(frame.get("name") or frame.get("relative_path") or "")).stem
    if not original:
        return ""
    return known.get(original, original)


def seed_session_marks(
    cfg: UserConfig, session: Session, parent: Path, frames: list[dict]
) -> dict:
    """Seed a new session's selects/rejects from catalog cull marks (GSD-321).

    Read-only on the catalog.  Each planned frame is looked up by the scanned
    root that holds ``parent`` plus its relative path.  A frame with no
    catalog row or no mark stays unmarked.  A mark the session already has is
    never replaced.  Returns counts plus a ``note`` when the catalog could not
    be read (an older schema, say); the session is still created.
    """
    from .catalog import CatalogSchemaError, cull_marks_for_paths

    counts: dict = {
        "seeded": 0, "keep": 0, "reject": 0, "existing": 0, "unmarked": 0, "note": "",
    }
    rels = [str(f.get("relative_path") or "") for f in frames]
    try:
        marks = cull_marks_for_paths(
            cfg.catalog_path, folder=parent, relative_paths=rels
        )
    except (CatalogSchemaError, sqlite3.Error) as e:
        # A damaged catalog file must not abort a finished session.
        counts["note"] = " ".join(str(e).split()) or "catalog unreadable"
        counts["unmarked"] = len(frames)
        return counts
    existing = _existing_mark_stems(session)
    known = _session_stems(session)
    selects, rejects = session.selects_dir(), session.rejects_dir()
    for frame in frames:
        rel = str(frame.get("relative_path") or "")
        state = marks.get(rel)
        if state not in ("keep", "reject"):
            counts["unmarked"] += 1
            continue
        stem = _session_stem_for(frame, known)
        if not stem:
            counts["unmarked"] += 1
            continue
        if _mark_matches(stem, existing):
            counts["existing"] += 1
            continue
        target = selects if state == "keep" else rejects
        target.mkdir(parents=True, exist_ok=True)
        (target / stem).touch(exist_ok=True)
        existing.add(stem)
        counts["seeded"] += 1
        counts[state] += 1
    return counts


def _log_seed_marks(session: Session, counts: dict) -> None:
    """One line in logs/import.log: how many marks came from the catalog."""
    line = (
        f"SEED MARKS seeded={counts.get('seeded', 0)} keep={counts.get('keep', 0)} "
        f"reject={counts.get('reject', 0)} existing={counts.get('existing', 0)} "
        f"unmarked={counts.get('unmarked', 0)}"
    )
    if counts.get("note"):
        line += f" note={counts['note']}"
    log = session.logs_dir() / "import.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _create_referenced(cfg: UserConfig, parent: Path, plan: dict) -> Session:
    shoot_date = date.fromisoformat(plan["date"])
    root = make_session_dir(cfg.archive_path(), shoot_date, plan["slug"])
    from .grade import validate_color_stock

    session = Session(
        name=plan["slug"],
        date=plan["date"],
        path=str(root),
        camera="X-E3",
        stock=cfg.default_stock or "acros",
        color_stock=validate_color_stock(cfg.color_stock),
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
    # GSD-321: start the new session from the catalog cull marks.
    _log_seed_marks(session, seed_session_marks(cfg, session, parent, plan["frames"]))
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
                stills=True,
            )
            session.source_mode = "copied"
            session.source_paths = {}
            save_session(session)
            # GSD-321: seed the new session's marks from the catalog.
            _log_seed_marks(
                session, seed_session_marks(cfg, session, parent, item["frames"])
            )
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

    Extracts the camera's embedded preview with exiftool (read-only). A JPG
    frame is its own preview (GSD-333): its embedded thumbnail if it has one,
    else the file itself, so a JPG card shows pictures on the page. Returns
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
    is_jpg = src.suffix.lower() in (".jpg", ".jpeg")
    produced, _missing = extract_previews([src], work, exiftool=exiftool)
    if not produced and is_jpg:
        produced, _missing = extract_previews(
            [src], work, exiftool=exiftool, tag="ThumbnailImage"
        )
    if not produced and is_jpg:
        # Last resort for a JPG with no embedded thumbnail: the file itself.
        try:
            shutil.copyfile(src, work / f"{src.stem}.jpg")
        except OSError:
            produced = []
        else:
            produced = [work / f"{src.stem}.jpg"]
    if not produced:
        shutil.rmtree(work, ignore_errors=True)
        return None
    cached.parent.mkdir(parents=True, exist_ok=True)
    produced[0].replace(cached)
    shutil.rmtree(work, ignore_errors=True)
    return cached
