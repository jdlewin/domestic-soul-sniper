"""GSD-321: sessionizer seeds a new session's marks from catalog cull marks.

A session made from a range starts with the keep and reject marks already
saved in the catalog.  Unmarked frames stay unmarked, the catalog is read
only, and a mark the session already has is never replaced.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import import_card, sessionize, web
from domestic_soul_sniper.catalog import init_catalog, set_cull_mark
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.session import load_session

SOURCE = "Card Share"

CAPTURE_TIMES = {
    "DSCF7001.RAF": datetime(2026, 8, 13, 9, 0, 0),
    "DSCF7002.RAF": datetime(2026, 8, 13, 9, 1, 30),
    "DSCF7003.RAF": datetime(2026, 8, 13, 9, 2, 10),
    "DSCF7004.RAF": datetime(2026, 8, 13, 9, 3, 0),
}

FIXTURE_FILES = {
    "DSCF7001.RAF": "DSCF7001.RAF",
    "DCIM/100FUJI/DSCF7002.RAF": "DSCF7002.RAF",
    "DCIM/100FUJI/DSCF7003.RAF": "DSCF7003.RAF",
    "DSCF7004.RAF": "DSCF7004.RAF",
}

# Catalog keys are relative to the scanned root (the "nas" folder), so the
# sessionizer folder "card" sits one level down.
CAT_7001 = "card/DSCF7001.RAF"
CAT_7002 = "card/DCIM/100FUJI/DSCF7002.RAF"
CAT_7003 = "card/DCIM/100FUJI/DSCF7003.RAF"
CAT_7004 = "card/DSCF7004.RAF"


@pytest.fixture()
def fake_exiftool(monkeypatch):
    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            dt = CAPTURE_TIMES.get(Path(p).name)
            if dt is None:
                continue
            out[str(p)] = {
                "DateTimeOriginal": dt.strftime("%Y:%m:%d %H:%M:%S"),
                "Model": "X-E3",
            }
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="t",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={"exiftool": "fake-exiftool"},
        catalog_path=str(tmp_path / "catalog.db"),
        proxy_root=str(tmp_path / "proxies"),
        raw_backup_enabled=False,
    )


def _fixture(tmp_path: Path) -> dict:
    root = tmp_path / "nas"
    parent = root / "card"
    for rel, name in FIXTURE_FILES.items():
        p = parent / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 2048)
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    return {"root": root, "parent": parent, "db": db, "cfg": _cfg(tmp_path)}


def _mark(db: Path, rel: str, state: str) -> dict:
    return set_cull_mark(db, source=SOURCE, relative_path=rel, state=state,
                         mark_source="library")


def _catalog_state(db: Path, rel: str) -> str | None:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT cull_state FROM files WHERE source = ? AND relative_path = ?",
            (SOURCE, rel),
        ).fetchone()
    finally:
        conn.close()
    return row["cull_state"] if row else None


def _marker_stems(folder: Path) -> set[str]:
    if not folder.is_dir():
        return set()
    return {p.name for p in folder.iterdir() if p.is_file()}


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            out[rel] = "<DIR>"
    return out


def test_referenced_range_gets_keep_and_reject_markers(fake_exiftool, tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7001, "keep")
    _mark(db, CAT_7002, "reject")
    before_source = _snapshot_tree(parent)

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Range One"}],
        mode="referenced",
    )
    assert len(sessions) == 1
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == {"DSCF7001"}
    assert _marker_stems(session.rejects_dir()) == {"DSCF7002"}
    # Unmarked frame gets neither marker.
    assert "DSCF7003" not in _marker_stems(session.selects_dir())
    assert "DSCF7003" not in _marker_stems(session.rejects_dir())
    # Catalog untouched, originals untouched.
    assert _catalog_state(db, CAT_7001) == "keep"
    assert _catalog_state(db, CAT_7002) == "reject"
    assert _catalog_state(db, CAT_7003) is None
    assert _snapshot_tree(parent) == before_source
    log = (session.logs_dir() / "import.log").read_text(encoding="utf-8")
    assert "SEED MARKS seeded=2 keep=1 reject=1" in log


def test_copied_range_gets_keep_and_reject_markers(fake_exiftool, tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7001, "keep")
    _mark(db, CAT_7002, "reject")
    before_source = _snapshot_tree(parent)

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Copies"}], mode="copied",
    )
    session = load_session(sessions[0].path)
    raws = {p.stem for p in session.list_raws()}
    assert len(raws) == 3
    kept = _marker_stems(session.selects_dir())
    rej = _marker_stems(session.rejects_dir())
    assert len(kept) == 1 and len(rej) == 1
    # Marker names are the session's own (renamed) stems, so the cull UI
    # matches them exactly.
    assert kept <= raws and rej <= raws
    assert next(iter(kept)).endswith("DSCF7001")
    assert next(iter(rej)).endswith("DSCF7002")
    assert not any(s.endswith("DSCF7003") for s in kept | rej)
    assert _snapshot_tree(parent) == before_source
    assert _catalog_state(db, CAT_7001) == "keep"


def test_unmarked_folder_gets_no_markers(fake_exiftool, tmp_path: Path) -> None:
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7004, "keep")  # outside the range

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Clean"}],
        mode="referenced",
    )
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == set()
    assert _marker_stems(session.rejects_dir()) == set()


def test_seed_does_not_overwrite_a_mark_the_session_already_has(
    fake_exiftool, tmp_path: Path
) -> None:
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]

    # Make the session with no catalog marks yet.
    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Existing"}],
        mode="referenced",
    )
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == set()
    assert _marker_stems(session.rejects_dir()) == set()
    # The user marks DSCF7001 as reject in the session.
    (session.rejects_dir() / "DSCF7001").touch()
    # Now the catalog says keep for DSCF7001 and reject for DSCF7002.
    _mark(db, CAT_7001, "keep")
    _mark(db, CAT_7002, "reject")

    frames = sessionize.list_frames(cfg, parent)[:3]
    counts = sessionize.seed_session_marks(cfg, session, parent, frames)
    assert counts["existing"] == 1
    assert counts["seeded"] == 1  # DSCF7002 still seeded
    assert _marker_stems(session.rejects_dir()) == {"DSCF7001", "DSCF7002"}
    assert _marker_stems(session.selects_dir()) == set()


def test_folder_outside_every_scanned_root_seeds_nothing(
    fake_exiftool, tmp_path: Path
) -> None:
    fx = _fixture(tmp_path)
    cfg = fx["cfg"]
    # Same catalog, but sessionize a folder that no scan run covers.
    other = tmp_path / "elsewhere" / "card"
    for rel, name in FIXTURE_FILES.items():
        p = other / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 2048)
    _mark(fx["db"], CAT_7001, "keep")

    sessions = sessionize.create_sessions(
        cfg, other, [{"start": 0, "end": 2, "name": "Outside"}],
        mode="referenced",
    )
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == set()
    assert _marker_stems(session.rejects_dir()) == set()


def test_missing_catalog_is_skipped_and_not_created(
    fake_exiftool, tmp_path: Path
) -> None:
    parent = tmp_path / "card"
    for rel, name in FIXTURE_FILES.items():
        p = parent / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 2048)
    cfg = _cfg(tmp_path)
    assert not Path(cfg.catalog_path).exists()

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "No Catalog"}],
        mode="referenced",
    )
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == set()
    assert _marker_stems(session.rejects_dir()) == set()
    assert not Path(cfg.catalog_path).exists()


def test_web_sessionize_flow_seeds_marks(fake_exiftool, tmp_path: Path, monkeypatch) -> None:
    """The sessionizer web flow creates a session whose marks already show."""
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7001, "keep")
    _mark(db, CAT_7002, "reject")
    monkeypatch.setattr(web, "_allowed_source", lambda p: Path(p).expanduser().resolve())

    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        req = urllib.request.Request(
            base + "/api/sessionize",
            data=json.dumps({
                "path": str(parent),
                "mode": "referenced",
                "ranges": [{"start": 0, "end": 2, "name": "Web Range"}],
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            job_key = json.loads(r.read())["job"]
        job: dict = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            qs = urllib.parse.urlencode({"path": job_key})
            with urllib.request.urlopen(f"{base}/api/job?{qs}", timeout=5) as r:
                job = json.loads(r.read())
            if job.get("state") in ("done", "error"):
                break
            time.sleep(0.05)
        assert job["state"] == "done", job
        made = job["sessions"][0]
        session = load_session(made["path"])
        assert _marker_stems(session.selects_dir()) == {"DSCF7001"}
        assert _marker_stems(session.rejects_dir()) == {"DSCF7002"}
    finally:
        srv.shutdown()
        srv.server_close()


def test_session_cull_ui_shows_seeded_marks(fake_exiftool, tmp_path: Path) -> None:
    """The cull UI opens the new session with the catalog states showing."""
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7001, "keep")
    _mark(db, CAT_7002, "reject")

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Cull View"}],
        mode="referenced",
    )
    session = load_session(sessions[0].path)
    proofs = session.proof_neutral_dir()
    proofs.mkdir(parents=True, exist_ok=True)
    for name in ("DSCF7001", "DSCF7002", "DSCF7003"):
        (proofs / f"{name}.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        qs = urllib.parse.urlencode({"path": session.path})
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/session?{qs}", timeout=5
        ) as r:
            payload = json.loads(r.read())
    finally:
        srv.shutdown()
        srv.server_close()
    states = {item["stem"]: item["state"] for item in payload["items"]}
    assert states == {"DSCF7001": "keep", "DSCF7002": "reject", "DSCF7003": ""}


def test_session_stem_map_handles_renamed_and_deduped_copies(tmp_path: Path) -> None:
    """Copied raws are renamed, and a collision copy ends with _2."""
    from domestic_soul_sniper.session import Session

    session = Session(
        name="Copies", date="2026-08-13", path=str(tmp_path / "sess"),
        source_mode="copied",
    )
    raw_dir = session.raw_dir()
    raw_dir.mkdir(parents=True, exist_ok=True)
    for name in (
        "20260813_090000_XE3_DSCF7001.RAF",
        "20260813_090130_XE3_DSCF7002_2.RAF",
    ):
        (raw_dir / name).write_bytes(b"x")

    known = sessionize._session_stems(session)
    assert sessionize._session_stem_for({"name": "DSCF7001.RAF"}, known) == (
        "20260813_090000_XE3_DSCF7001"
    )
    assert sessionize._session_stem_for({"name": "DSCF7002.RAF"}, known) == (
        "20260813_090130_XE3_DSCF7002_2"
    )
    # A frame the session does not hold keeps its own stem.
    assert sessionize._session_stem_for({"name": "DSCF7099.RAF"}, known) == "DSCF7099"


@pytest.mark.parametrize("mode", ["referenced", "copied"])
def test_damaged_catalog_still_makes_the_session(
    fake_exiftool, tmp_path: Path, mode: str
) -> None:
    """A damaged catalog file must not stop session making half way."""
    fx = _fixture(tmp_path)
    db, parent, cfg = fx["db"], fx["parent"], fx["cfg"]
    _mark(db, CAT_7001, "keep")
    for suffix in ("-wal", "-shm"):
        side = Path(str(db) + suffix)
        if side.exists():
            side.unlink()
    db.write_bytes(b"not a sqlite catalog " * 200)

    sessions = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Damaged"}], mode=mode,
    )
    assert len(sessions) == 1
    session = load_session(sessions[0].path)
    assert _marker_stems(session.selects_dir()) == set()
    assert _marker_stems(session.rejects_dir()) == set()
    log = (session.logs_dir() / "import.log").read_text(encoding="utf-8")
    assert "SEED MARKS seeded=0 keep=0 reject=0" in log
    assert "unmarked=3" in log and "note=" in log
