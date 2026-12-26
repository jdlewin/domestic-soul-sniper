"""GSD-332: skateboard acceptance checks — count the files, say pass or fail.

One run of the whole happy path (card -> sessionize -> cull -> grade ->
export -> NAS/Plex -> purge) is checked stage by stage against the bar in
``docs/gsd-332-acceptance-run.md``.

Every number is read from the same code the pipeline uses (status, purge,
session), so a pass means the session itself is complete, not that a folder
happens to look right.  Nothing here writes, deletes, or syncs anything.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import UserConfig, load_config
from .purge import (
    classify_frames,
    hygiene,
    purge_plan,
    rejected_manifest,
)
from .session import Session, frame_stem, list_jpegs

#: Stage number -> short label, matching the runbook steps (minus prep/retro).
STAGES: dict[int, str] = {
    1: "import + sessionize",
    2: "cull",
    3: "grade",
    4: "meta",
    5: "export",
    6: "distribution",
    7: "purge",
}

EXPECTED_VARIANTS = ("mono", "color")
PURGE_MANIFEST_PREFIX = "purge-manifest-"


def _check(check_id: str, ok: bool | None, detail: str) -> dict[str, Any]:
    """One line of evidence.  ``ok=None`` is information only, never a fail."""
    return {"id": check_id, "ok": ok, "detail": detail}


def _sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _missing_files(directory: Path | None, stems: list[str], suffix: str) -> list[str]:
    """Kept stems with no ``<stem><suffix>`` file in ``directory``."""
    if directory is None:
        return list(stems)
    return [stem for stem in stems if not (directory / f"{stem}{suffix}.jpg").is_file()]


def _frames(session: Session, cfg: UserConfig | None, now: float | None) -> dict[str, int]:
    return hygiene(session, cfg=cfg, now=now)["frames"]


# ---------------------------------------------------------------------------
# Stage 1: import + sessionize
# ---------------------------------------------------------------------------


def _stage_import(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    raws = session.list_raws()
    n_raw = len(raws)
    recorded = int(session.counts.get("raw") or 0)
    checks = [
        _check(
            "local copies",
            n_raw > 0 and (recorded == 0 or n_raw == recorded),
            f"{n_raw} RAW file(s) in raw/, session.yaml says {recorded}",
        ),
        _check(
            "copied mode",
            session.source_mode == "copied",
            f"source_mode={session.source_mode}",
        ),
    ]
    missing_ck = sorted(raw.name for raw in raws if raw.name not in session.checksums)
    checks.append(
        _check(
            "sha256 checksums",
            bool(raws) and not missing_ck,
            f"{len(session.checksums)} checksum(s) recorded, {len(missing_ck)} RAW(s) unlisted",
        )
    )
    block = session.raw_backup or {}
    files = int(block.get("files") or 0)
    verified_files = int(block.get("verified_files") or 0)
    baseline = max(n_raw, len(session.checksums))
    checks.append(
        _check(
            "NAS raw tree verified",
            bool(block.get("verified"))
            and files == verified_files
            and baseline > 0
            and files >= baseline
            and bool(block.get("nas")),
            f"verified={bool(block.get('verified'))} files={files} "
            f"verified_files={verified_files} nas={block.get('nas') or '-'}",
        )
    )
    return checks


# ---------------------------------------------------------------------------
# Stage 2: cull inside each session
# ---------------------------------------------------------------------------


def _stage_cull(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    frames = _frames(session, cfg, now)
    total, kept, rejected = frames["total"], frames["kept"], frames["rejected"]
    undecided = frames["undecided"]
    proofs = list_jpegs(session.proof_neutral_dir())
    selects = session.select_stems()
    if kept == 0:
        selects_check = _check("selects match kept", None, "no kept frames in this session")
    else:
        have = None if selects is None else len(selects)
        selects_check = _check(
            "selects match kept",
            have == kept,
            f"selects entries={have if have is not None else '-'} kept={kept}",
        )
    return [
        _check(
            "proofs for every frame",
            total > 0 and len(proofs) == total,
            f"{len(proofs)} proof file(s) for {total} frame(s)",
        ),
        _check(
            "no undecided frames",
            total > 0 and undecided == 0,
            f"kept={kept} rejected={rejected} undecided={undecided}",
        ),
        selects_check,
    ]


# ---------------------------------------------------------------------------
# Stage 3: grade mono + color for every kept frame
# ---------------------------------------------------------------------------


def _stage_grade(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    kept, _rejected, _undecided = classify_frames(session)
    counts = session.output_counts()
    checks = [
        _check(
            "color stock set",
            bool(session.color_stock),
            f"stock={session.stock} color_stock={session.color_stock or '-'}",
        )
    ]
    for variant in EXPECTED_VARIANTS:
        directory = session.graded_variant_dir(variant)
        missing = _missing_files(directory, kept, "")
        on_disk = counts.get(f"graded_{variant}", 0)
        checks.append(
            _check(
                f"graded {variant}",
                bool(kept) and not missing and on_disk == len(kept),
                f"{on_disk} file(s) for {len(kept)} kept, {len(missing)} missing",
            )
        )
    return checks


# ---------------------------------------------------------------------------
# Stage 4: meta + originals untouched
# ---------------------------------------------------------------------------


def _stage_meta(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    raws = session.list_raws()
    changed: list[str] = []
    checked = 0
    for raw in raws:
        want = session.checksums.get(raw.name)
        if not want:
            continue
        checked += 1
        if _sha256_file(raw) != want:
            changed.append(raw.name)
    dates = (
        f"first={session.corrected_first_dt or session.original_first_dt or '-'} "
        f"original={session.original_first_dt or '-'} shift={session.time_shift or '-'} "
        f"offset={session.dt_offset_seconds}s"
    )
    return [
        _check(
            "meta applied",
            bool(session.stages.meta_applied),
            f"keywords={len(session.keywords)} gps={session.gps or '-'} "
            f"strip_gps={session.strip_gps}",
        ),
        _check(
            "originals untouched",
            not changed,
            f"{checked} local RAW(s) hashed against session.yaml checksums, "
            f"{len(changed)} changed",
        ),
        _check("capture dates", None, dates),
    ]


# ---------------------------------------------------------------------------
# Stage 5: export print + web for both variants
# ---------------------------------------------------------------------------


def _stage_export(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    kept, _rejected, _undecided = classify_frames(session)
    counts = session.output_counts()
    checks: list[dict[str, Any]] = []
    for kind, suffix in (("print", "_print"), ("web", "_web")):
        folders = session.variant_dirs(kind)
        for variant in EXPECTED_VARIANTS:
            directory = folders.get(variant)
            if directory is None:
                checks.append(
                    _check(
                        f"export {kind} {variant}",
                        False,
                        "folder missing: session has no color variant",
                    )
                )
                continue
            missing = _missing_files(directory, kept, suffix)
            on_disk = counts.get(f"export_{kind}_{variant}", 0)
            checks.append(
                _check(
                    f"export {kind} {variant}",
                    bool(kept) and not missing and on_disk == len(kept),
                    f"{on_disk} file(s) for {len(kept)} kept, {len(missing)} missing",
                )
            )
    files_total = sum(
        len(list_jpegs(directory))
        for kind in ("print", "web")
        for directory in session.variant_dirs(kind).values()
    )
    want = len(kept) * len(EXPECTED_VARIANTS) * 2
    checks.append(
        _check(
            "four files per kept frame",
            bool(kept) and files_total == want,
            f"{files_total} export file(s), expected {want}",
        )
    )
    strip_log = session.logs_dir() / "export-strip.log"
    checks.append(
        _check(
            "sensitive data stripped",
            strip_log.is_file(),
            f"strip log: {strip_log.name if strip_log.is_file() else 'missing'}",
        )
    )
    fallback = int(session.counts.get("export_web_fullres_fallback") or 0)
    checks.append(
        _check(
            "web exports really resized",
            fallback == 0,
            f"full-res fallback flag={fallback}",
        )
    )
    return checks


# ---------------------------------------------------------------------------
# Stage 6: NAS distribution
# ---------------------------------------------------------------------------


def _stage_distribution(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    block = session.sync or {}
    last = block.get("last_result") or {}
    errors = last.get("errors") or []
    conflicts = last.get("conflicts") or []
    checks = [
        _check(
            "pushed to the NAS",
            block.get("last_direction") == "push"
            and bool(block.get("remote_path"))
            and not errors
            and not conflicts,
            f"direction={block.get('last_direction') or '-'} "
            f"remote={block.get('remote_path') or '-'} "
            f"errors={len(errors)} conflicts={len(conflicts)}",
        )
    ]
    manifest = block.get("manifest") or {}
    finished: list[str] = []
    for kind in ("print", "web"):
        for directory in session.variant_dirs(kind).values():
            for path in list_jpegs(directory):
                finished.append(str(path.relative_to(session.root())))
    missing_finished = [rel for rel in finished if rel not in manifest]
    checks.append(
        _check(
            "finished files in sync manifest",
            bool(finished) and not missing_finished,
            f"{len(finished) - len(missing_finished)} of {len(finished)} "
            "exported file(s) recorded",
        )
    )
    decisions: list[str] = []
    for name in ("selects", "rejects"):
        folder = session.root() / name
        if not folder.is_dir():
            continue
        for marker in sorted(folder.iterdir()):
            if marker.is_file() and not marker.name.startswith("."):
                decisions.append(str(marker.relative_to(session.root())))
    missing_decisions = [rel for rel in decisions if rel not in manifest]
    checks.append(
        _check(
            "decision files in sync manifest",
            not missing_decisions,
            f"{len(decisions) - len(missing_decisions)} of {len(decisions)} "
            "marker(s) recorded",
        )
    )
    checks.append(
        _check(
            "catalog snapshot",
            None,
            "taken on the NAS after the marks: photo catalog snapshot --push",
        )
    )
    return checks


# ---------------------------------------------------------------------------
# Stage 7: first real purge (gate, then the run)
# ---------------------------------------------------------------------------


def _latest_purge_manifest(session: Session) -> tuple[Path | None, dict[str, Any] | None]:
    logs = session.logs_dir()
    if not logs.is_dir():
        return None, None
    found = sorted(logs.glob(f"{PURGE_MANIFEST_PREFIX}*.json"))
    if not found:
        return None, None
    path = found[-1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return path, None
    return path, data if isinstance(data, dict) else None


def _keeper_present(session: Session, stem: str, local_stems: set[str]) -> bool:
    if stem in local_stems:
        return True
    block = session.raw_backup or {}
    if not block.get("verified"):
        return False
    return any(frame_stem(Path(name)) == stem for name in session.checksums)


def _stage_purge(
    session: Session, *, cfg: UserConfig | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    plan = purge_plan(session, cfg=cfg, now=now)
    checks = [
        _check(
            "gate clear",
            not plan["blocked"] and not plan["problems"] and plan["keepers_exported"],
            f"blocked={len(plan['blocked'])} problems={len(plan['problems'])} "
            f"keepers_exported={plan['keepers_exported']}",
        ),
        _check(
            "dry-run manifest for the owner",
            None,
            f"eligible images={plan['images']} files={plan['files']} "
            f"bytes={plan['bytes']} waiting={len(plan['waiting'])} "
            f"cooling_off={plan['cooling_off_days']}d ({plan['cooling_off_source']})",
        ),
    ]
    kept, _rejected, _undecided = classify_frames(session)
    markers = session.reject_stems()
    manifest_path, manifest = _latest_purge_manifest(session)
    if not markers and manifest is None:
        detail = "no rejected frames in this session: nothing to purge"
        checks.extend(
            [
                _check("purge executed", None, detail),
                _check("rejects deleted", None, detail),
            ]
        )
    else:
        errors = (manifest or {}).get("errors") or []
        ok_run = (
            manifest is not None
            and int(manifest.get("files") or 0) > 0
            and not errors
        )
        checks.append(
            _check(
                "purge executed",
                ok_run,
                f"manifest={manifest_path.name if manifest_path else '-'} "
                f"files={(manifest or {}).get('files', 0)} "
                f"images={(manifest or {}).get('images', 0)} "
                f"bytes_freed={(manifest or {}).get('bytes_freed', 0)} "
                f"errors={len(errors)}",
            )
        )
        remaining = rejected_manifest(session)
        checks.append(
            _check(
                "rejects gone",
                manifest is not None and remaining["files"] == 0,
                f"{remaining['files']} rejected file(s) left in "
                f"{remaining['images']} image(s)",
            )
        )
    local_stems = {frame_stem(raw) for raw in session.list_raws()}
    gone = [stem for stem in kept if not _keeper_present(session, stem, local_stems)]
    gaps: list[str] = []
    for kind, suffix in (("print", "_print"), ("web", "_web")):
        folders = session.variant_dirs(kind)
        for variant in EXPECTED_VARIANTS:
            for stem in _missing_files(folders.get(variant), kept, suffix):
                gaps.append(f"{kind}/{variant}:{stem}")
    checks.append(
        _check(
            "keepers intact",
            bool(kept) and not gone and not gaps,
            f"{len(kept)} kept frame(s), {len(gone)} RAW(s) missing, "
            f"{len(gaps)} export(s) missing",
        )
    )
    return checks


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

Runner = Callable[..., list[dict[str, Any]]]

_RUNNERS: dict[int, Runner] = {
    1: _stage_import,
    2: _stage_cull,
    3: _stage_grade,
    4: _stage_meta,
    5: _stage_export,
    6: _stage_distribution,
    7: _stage_purge,
}


def parse_stage(value: object) -> list[int]:
    """``all`` / ``None`` -> every stage; ``3`` or ``1,2,3`` -> those stages."""
    if value is None:
        return list(STAGES)
    if isinstance(value, int):
        stages = [value]
    else:
        text = str(value).strip().lower()
        if text in ("", "all", "*"):
            return list(STAGES)
        stages = []
        for part in text.replace(" ", "").split(","):
            if not part:
                continue
            try:
                stages.append(int(part))
            except ValueError as exc:
                raise ValueError(f"unknown stage {part!r}; want 1-7 or all") from exc
    for stage in stages:
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage}; want 1-7 or all")
    return sorted(dict.fromkeys(stages))


def _session_totals(session: Session, cfg: UserConfig | None, now: float | None) -> dict[str, int]:
    frames = _frames(session, cfg, now)
    live = session.output_counts()
    raws = len(session.list_raws())
    export_files = sum(
        len(list_jpegs(directory))
        for kind in ("print", "web")
        for directory in session.variant_dirs(kind).values()
    )
    return {
        "raw": raws,
        "frames": frames["total"],
        "kept": frames["kept"],
        "rejected": frames["rejected"],
        "undecided": frames["undecided"],
        "graded_mono": live.get("graded_mono", 0),
        "graded_color": live.get("graded_color", 0),
        "graded": live.get("graded", 0),
        "export_print": live.get("export_print", 0),
        "export_web": live.get("export_web", 0),
        "export_print_mono": live.get("export_print_mono", 0),
        "export_print_color": live.get("export_print_color", 0),
        "export_web_mono": live.get("export_web_mono", 0),
        "export_web_color": live.get("export_web_color", 0),
        "export_files": export_files,
    }


def _card_rafs(card: Path | None) -> int | None:
    if card is None:
        return None
    root = Path(card).expanduser()
    if not root.is_dir():
        raise NotADirectoryError(f"card folder not found: {root}")
    return sum(
        1
        for path in root.rglob("*")
        if path.is_file() and path.suffix.upper() == ".RAF"
    )


def check_sessions(
    sessions: list[Session],
    *,
    stage: object = "all",
    cfg: UserConfig | None = None,
    now: float | None = None,
    card: Path | None = None,
) -> dict[str, Any]:
    """Run the acceptance checks for ``stage`` over every session given."""
    if not sessions:
        raise ValueError("no sessions given")
    cfg = cfg if cfg is not None else (load_config() or UserConfig())
    now_ts = time.time() if now is None else float(now)
    stages = parse_stage(stage)

    rows: list[dict[str, Any]] = []
    totals = {
        "raw": 0,
        "frames": 0,
        "kept": 0,
        "rejected": 0,
        "undecided": 0,
        "graded_mono": 0,
        "graded_color": 0,
        "graded": 0,
        "export_print": 0,
        "export_web": 0,
        "export_print_mono": 0,
        "export_print_color": 0,
        "export_web_mono": 0,
        "export_web_color": 0,
        "export_files": 0,
    }
    for session in sessions:
        counts = _session_totals(session, cfg, now_ts)
        for key, value in counts.items():
            totals[key] += value
        stage_rows: dict[str, Any] = {}
        for number in stages:
            checks = _RUNNERS[number](session, cfg=cfg, now=now_ts)
            stage_rows[str(number)] = {
                "stage": number,
                "name": STAGES[number],
                "checks": checks,
                "ok": all(c["ok"] is not False for c in checks),
            }
        rows.append(
            {
                "name": session.name,
                "date": session.date,
                "path": str(session.root()),
                "counts": counts,
                "stages": stage_rows,
                "ok": all(row["ok"] for row in stage_rows.values()),
            }
        )

    card_report: dict[str, Any] = {"rafs": None, "session_raws": totals["raw"], "ok": None}
    rafs = _card_rafs(card)
    if rafs is not None:
        card_report = {
            "rafs": rafs,
            "session_raws": totals["raw"],
            "ok": rafs == totals["raw"] and 1 in stages,
        }
    ok = all(row["ok"] for row in rows) and card_report["ok"] is not False
    return {
        "stage": stages,
        "sessions": rows,
        "totals": totals,
        "card": card_report,
        "ok": ok,
    }


def _mark(ok: bool | None) -> str:
    if ok is None:
        return "info"
    return "PASS" if ok else "FAIL"


def format_human(report: dict[str, Any]) -> str:
    stage_label = "all" if len(report["stage"]) == len(STAGES) else ",".join(
        str(s) for s in report["stage"]
    )
    lines = [
        (
            f"GSD-332 acceptance check: stage {stage_label}, "
            f"{len(report['sessions'])} session(s)"
        )
    ]
    card = report["card"]
    if card["rafs"] is not None:
        verdict = "PASS" if card["ok"] else "FAIL"
        lines.append(
            f"card RAFs={card['rafs']} session RAWs={card['session_raws']}  {verdict}"
        )
    failures = 0
    for row in report["sessions"]:
        lines.append("")
        lines.append(f"[{row['name']}] {row['date']}  -> {'PASS' if row['ok'] else 'FAIL'}")
        for key in sorted(row["stages"], key=int):
            stage = row["stages"][key]
            lines.append(
                f"  stage {key} {stage['name']}: {'PASS' if stage['ok'] else 'FAIL'}"
            )
            for check in stage["checks"]:
                if check["ok"] is False:
                    failures += 1
                lines.append(
                    f"    {_mark(check['ok'])} {check['id']}: {check['detail']}"
                )
    totals = report["totals"]
    lines.append("")
    lines.append(
        "totals: frames={frames} kept={kept} rejected={rejected} "
        "undecided={undecided} graded_mono={graded_mono} "
        "graded_color={graded_color} export_files={export_files}".format(**totals)
    )
    checks_total = sum(
        len(stage["checks"])
        for row in report["sessions"]
        for stage in row["stages"].values()
    )
    if report["ok"]:
        lines.append(
            f"RESULT: PASS ({checks_total} check(s), {failures} failed)"
        )
    else:
        lines.append(
            f"RESULT: FAIL ({checks_total} check(s), {failures} failed)"
        )
    return "\n".join(lines)


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=False)
