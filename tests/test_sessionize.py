"""GSD-300: sessionizer splits a parent folder into named sessions.

Fixture tree, fake exiftool, no real RAFs. Covers both modes end to end and
proves the source tree is byte-identical afterwards.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import import_card, purge, sessionize, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import load_session
from domestic_soul_sniper.status import build_status

# name -> capture time (unsorted on purpose: list order is not capture order)
CAPTURE_TIMES = {
    "DSCF7001.RAF": datetime(2026, 8, 13, 9, 0, 0),
    "DSCF7002.RAF": datetime(2026, 8, 13, 9, 1, 30),
    "DSCF7003.RAF": datetime(2026, 8, 13, 9, 2, 10),
    "DSCF7004.RAF": datetime(2026, 8, 13, 9, 3, 0),
    "DSCF7005.RAF": datetime(2026, 8, 15, 17, 40, 0),
    "DSCF7006.RAF": datetime(2026, 8, 15, 17, 41, 0),
}

FIXTURE_FILES = {
    "DSCF7001.RAF": "DSCF7001.RAF",
    "DCIM/100FUJI/DSCF7002.RAF": "DSCF7002.RAF",
    "DCIM/100FUJI/DSCF7003.RAF": "DSCF7003.RAF",
    "DSCF7004.RAF": "DSCF7004.RAF",
    "DSCF7005.RAF": "DSCF7005.RAF",
    "DSCF7006.RAF": "DSCF7006.RAF",
}

CAPTURE_ORDER = [
    "DSCF7001.RAF",
    "DSCF7002.RAF",
    "DSCF7003.RAF",
    "DSCF7004.RAF",
    "DSCF7005.RAF",
    "DSCF7006.RAF",
]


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


def _cfg(archive_root: Path, tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="t",
        copyright="",
        contact="",
        archive_root=str(archive_root),
        default_stock="acros",
        tools={"exiftool": "fake-exiftool"},
        catalog_path=str(tmp_path / "catalog.db"),
        proxy_root=str(tmp_path / "proxies"),
        raw_backup_enabled=False,
    )


def _make_fixture(parent: Path) -> None:
    for rel, name in FIXTURE_FILES.items():
        p = parent / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 4096)
    (parent / "notes.txt").write_text("leave me alone", encoding="utf-8")


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file() and not p.is_symlink():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            out[rel] = "<DIR>"
    return out


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _catalog_fixture(tmp_path: Path):
    from domestic_soul_sniper.catalog import init_catalog
    from domestic_soul_sniper.scanner import scan_local

    root = tmp_path / "nas" / "Family Photos"
    payloads = {
        "2021/2021-09/2021-09-19T12-00-00_a.jpg": b"\xff\xd8" + b"a" * 300,
        "2021/2021-09/2021-09-19T12-05-00_b.RAF": b"II*\x00" + b"b" * 300,
        "2021/2021-09/clip.mov": b"fake mov bytes",
        "2021/2021-10/2021-10-01T09-00-00_z.jpg": b"\xff\xd8" + b"z" * 300,
        # Undated phone export: no EXIF/filename datetime anywhere; only
        # the folder month 2022-01 can date it (the reported failure).
        "2022/2022-01/IMG_4073.HEIC": b"ftypheic" + b"h" * 300,
    }
    for rel, payload in payloads.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    db = Path(cfg.catalog_path)
    init_catalog(db)
    scan_local(root, db, source="Family Photos")
    return cfg, root, payloads


def test_catalog_still_frames_lists_prefix_in_capture_order(tmp_path: Path) -> None:
    cfg, _root, _payloads = _catalog_fixture(tmp_path)

    frames = sessionize.list_catalog_frames(cfg, "Family Photos", "2021/2021-09")

    # Stills only (the .mov is excluded), capture order, catalog rel paths.
    assert [f["name"] for f in frames] == [
        "2021-09-19T12-00-00_a.jpg",
        "2021-09-19T12-05-00_b.RAF",
    ]
    assert frames[0]["relative_path"] == "2021/2021-09/2021-09-19T12-00-00_a.jpg"
    assert frames[0]["dt"].startswith("2021-09-19T12:00")
    assert frames[0]["index"] == 0


def test_create_sessions_from_catalog_referenced(tmp_path: Path) -> None:
    cfg, root, _payloads = _catalog_fixture(tmp_path)

    created = sessionize.create_sessions_from_catalog(
        cfg,
        "Family Photos",
        "2021/2021-09",
        [{"start": 0, "end": 1, "name": "weaving"}],
        mode="referenced",
    )

    assert len(created) == 1
    session = created[0]
    assert session.name == "weaving"
    assert session.date == "2021-09-19"
    assert session.source_mode == "referenced"
    expected = str(root / "2021/2021-09/2021-09-19T12-00-00_a.jpg")
    assert list(session.source_paths.values())[0] == expected
    assert (Path(session.path) / "session.yaml").is_file()
    loaded = load_session(session.path)
    assert loaded.name == "weaving"
    assert loaded.counts["raw"] == 2


def test_create_sessions_from_catalog_copied(tmp_path: Path, monkeypatch) -> None:
    cfg, _root, payloads = _catalog_fixture(tmp_path)

    def _fake_proof(cfg, session, **_kw):
        session.stages.proofed = True
        return session

    monkeypatch.setattr(sessionize.proof, "run_proof", _fake_proof)

    created = sessionize.create_sessions_from_catalog(
        cfg,
        "Family Photos",
        "2021/2021-09",
        [{"start": 0, "end": 0, "name": "copied-one"}],
        mode="copied",
    )

    assert len(created) == 1
    session = created[0]
    assert session.source_mode == "copied"
    copied = Path(session.path) / "raw" / "2021-09-19T12-00-00_a.jpg"
    assert copied.read_bytes() == payloads["2021/2021-09/2021-09-19T12-00-00_a.jpg"]
    assert (Path(session.path) / "session.yaml").is_file()


def test_create_session_from_explicit_frames(tmp_path: Path) -> None:
    cfg, root, _payloads = _catalog_fixture(tmp_path)

    # Non-contiguous, out of order input: exactly these two frames, capture
    # order, no range slice of any folder listing involved.
    session = sessionize.create_session_from_frames(
        cfg,
        "Family Photos",
        [
            "2021/2021-10/2021-10-01T09-00-00_z.jpg",
            "2021/2021-09/2021-09-19T12-00-00_a.jpg",
        ],
        "explicit-two",
        mode="referenced",
    )

    assert session.name == "explicit-two"
    assert session.date == "2021-09-19"
    assert session.counts["raw"] == 2
    assert sorted(session.source_paths.values()) == sorted([
        str(root / "2021/2021-09/2021-09-19T12-00-00_a.jpg"),
        str(root / "2021/2021-10/2021-10-01T09-00-00_z.jpg"),
    ])
    assert (Path(session.path) / "session.yaml").is_file()


def test_create_session_from_explicit_frames_rejects_missing(tmp_path: Path) -> None:
    cfg, _root, _payloads = _catalog_fixture(tmp_path)

    with pytest.raises(ValueError, match="not catalog stills"):
        sessionize.create_session_from_frames(
            cfg,
            "Family Photos",
            ["2021/2021-09/clip.mov"],
            "nope",
            mode="referenced",
        )


def test_create_session_from_undated_heic_uses_folder_month(
    tmp_path: Path,
) -> None:
    cfg, _root, _payloads = _catalog_fixture(tmp_path)

    session = sessionize.create_session_from_frames(
        cfg,
        "Family Photos",
        ["2022/2022-01/IMG_4073.HEIC"],
        "undated-heic",
        mode="referenced",
    )

    assert session.date == "2022-01-01"
    assert session.counts["raw"] == 1
    assert list(session.source_paths.values()) == [
        str(_root / "2022/2022-01/IMG_4073.HEIC")
    ]


def test_create_copied_heic_session_fills_proofs(tmp_path: Path, monkeypatch) -> None:
    from domestic_soul_sniper import thumbs

    cfg, _root, _payloads = _catalog_fixture(tmp_path)

    def _boom(*_a, **_k):
        raise AssertionError("RAF proof path must not run for HEIC-only sessions")

    monkeypatch.setattr(sessionize.proof, "run_proof", _boom)
    monkeypatch.setattr(
        thumbs,
        "thumb_for",
        lambda cfg, source, rel, edge=320: {
            "body": b"\xff\xd8proof\xff\xd9",
            "placeholder": False,
        },
    )

    session = sessionize.create_session_from_frames(
        cfg,
        "Family Photos",
        ["2022/2022-01/IMG_4073.HEIC"],
        "heic-copy",
        mode="copied",
    )

    proof = session.proof_neutral_dir() / "IMG_4073.jpg"
    assert proof.is_file()
    assert proof.read_bytes().startswith(b"\xff\xd8")
    assert session.stages.proofed is True


def test_list_frames_is_capture_order(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    frames = sessionize.list_frames(_cfg(tmp_path / "archive", tmp_path), parent)
    assert [f["name"] for f in frames] == CAPTURE_ORDER
    assert frames[0]["relative_path"] == "DSCF7001.RAF"
    assert frames[1]["relative_path"] == "DCIM/100FUJI/DSCF7002.RAF"
    # nested DCIM frames keep their relative path
    nested = {f["name"]: f["relative_path"] for f in frames}
    assert nested["DSCF7002.RAF"] == "DCIM/100FUJI/DSCF7002.RAF"
    assert frames[0]["dt"] == "2026-08-13T09:00:00"
    assert all(f["camera"] == "X-E3" for f in frames)


def test_proposed_ranges_split_on_gap(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    frames = sessionize.list_frames(_cfg(tmp_path / "archive", tmp_path), parent)
    proposed = sessionize.proposed_ranges(frames)
    assert proposed == [
        {"start": 0, "end": 3, "name": "alpha"},
        {"start": 4, "end": 5, "name": "bravo"},
    ]


def test_end_to_end_copies_then_backlog_keeps_source_identical(
    fake_exiftool, tmp_path: Path
) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    archive = tmp_path / "archive"
    cfg = _cfg(archive, tmp_path)
    before = _snapshot_tree(parent)

    # Copies mode: 3 named sessions in one pass.
    copies = sessionize.create_sessions(
        cfg,
        parent,
        [
            {"start": 0, "end": 1, "name": "Alpha"},
            {"start": 2, "end": 3, "name": "Bravo"},
            {"start": 4, "end": 5, "name": "Charlie"},
        ],
        mode="copied",
    )
    assert [s.name for s in copies] == ["alpha", "bravo", "charlie"]
    assert [s.date for s in copies] == ["2026-08-13", "2026-08-13", "2026-08-15"]
    assert [s.counts["raw"] for s in copies] == [2, 2, 2]

    loaded = [load_session(s.path) for s in copies]
    assert all(s.source_mode == "copied" for s in loaded)
    assert all(s.source_paths == {} for s in loaded)
    assert [Path(s.path).name for s in loaded] == [
        "2026-08-13-alpha",
        "2026-08-13-bravo",
        "2026-08-15-charlie",
    ]
    alpha_raw = sorted(p.name for p in loaded[0].list_raws())
    assert alpha_raw == [
        "20260813_090000_X-E3_DSCF7001.RAF",
        "20260813_090130_X-E3_DSCF7002.RAF",
    ]
    for sess, originals in zip(
        loaded,
        [
            ["DSCF7001.RAF", "DSCF7002.RAF"],
            ["DSCF7003.RAF", "DSCF7004.RAF"],
            ["DSCF7005.RAF", "DSCF7006.RAF"],
        ],
    ):
        src_hashes = {
            _sha256(parent / rel)
            for rel, name in FIXTURE_FILES.items()
            if name in originals
        }
        assert set(sess.checksums.values()) == src_hashes
        for raw in sess.list_raws():
            assert _sha256(raw) in src_hashes

    # Backlog mode: one session that references the originals in place.
    backlog = sessionize.create_sessions(
        cfg,
        parent,
        [{"start": 0, "end": 2, "name": "Backlog One"}],
        mode="referenced",
    )
    assert len(backlog) == 1
    ref = load_session(backlog[0].path)
    assert ref.source_mode == "referenced"
    assert ref.name == "backlog-one"
    assert Path(ref.path).name == "2026-08-13-backlog-one"
    assert list(ref.raw_dir().iterdir()) == []  # nothing copied
    assert ref.counts["raw"] == 3
    assert ref.counts["referenced"] == 3
    assert ref.checksums == {}
    expected_paths = {
        "DSCF7001": str((parent / "DSCF7001.RAF").resolve()),
        "DSCF7002": str((parent / "DCIM/100FUJI/DSCF7002.RAF").resolve()),
        "DSCF7003": str((parent / "DCIM/100FUJI/DSCF7003.RAF").resolve()),
    }
    assert ref.source_paths == expected_paths
    assert [p.name for p in ref.list_raws()] == [
        "DSCF7001.RAF",
        "DSCF7002.RAF",
        "DSCF7003.RAF",
    ]
    assert build_status(ref)["counts"]["raw"] == 3
    manifest_text = (Path(ref.path) / "session.yaml").read_text(encoding="utf-8")
    assert "source_mode: referenced" in manifest_text
    assert "source_paths:" in manifest_text
    assert "DSCF7001:" in manifest_text

    # A referenced session can never delete its originals.
    with pytest.raises(RuntimeError, match="referenced session"):
        purge.delete_rejected(ref)

    # Nothing in the source tree moved, changed, or grew.
    assert _snapshot_tree(parent) == before


def test_proof_reads_referenced_originals_in_place(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A referenced session proves from the originals without touching them."""
    from domestic_soul_sniper import proof as proof_mod

    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    before = _snapshot_tree(parent)

    ref = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Backlog"}], mode="referenced"
    )[0]

    def fake_previews(inputs, output_dir, exiftool=None):
        output_dir.mkdir(parents=True, exist_ok=True)
        out = []
        for src in inputs:
            dest = output_dir / f"{src.stem}.jpg"
            dest.write_bytes(b"jpeg:" + src.name.encode())
            out.append(dest)
        return out, []

    monkeypatch.setattr(proof_mod, "extract_previews", fake_previews)
    done = proof_mod.run_proof(cfg, ref, use_rt_fallback=False)
    assert done.counts["proof_neutral"] == 3
    assert sorted(p.name for p in done.proof_neutral_dir().glob("*.jpg")) == [
        "DSCF7001.jpg", "DSCF7002.jpg", "DSCF7003.jpg",
    ]
    assert _snapshot_tree(parent) == before


def test_ranges_validation(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)

    with pytest.raises(ValueError, match="overlaps"):
        sessionize.create_sessions(
            cfg, parent,
            [{"start": 0, "end": 2, "name": "A"}, {"start": 2, "end": 4, "name": "B"}],
        )
    with pytest.raises(ValueError, match="outside the folder"):
        sessionize.create_sessions(cfg, parent, [{"start": 0, "end": 6, "name": "A"}])
    with pytest.raises(ValueError, match="needs a name"):
        sessionize.create_sessions(cfg, parent, [{"start": 0, "end": 1, "name": "  "}])
    with pytest.raises(ValueError, match="two ranges use the name"):
        sessionize.create_sessions(
            cfg, parent,
            [{"start": 0, "end": 1, "name": "Same"}, {"start": 2, "end": 3, "name": "same"}],
        )
    with pytest.raises(ValueError, match="mode must be"):
        sessionize.create_sessions(
            cfg, parent, [{"start": 0, "end": 1, "name": "A"}], mode="move"
        )
    with pytest.raises(ValueError, match="at least one range"):
        sessionize.create_sessions(cfg, parent, [])
    assert not (tmp_path / "archive").exists()  # validation failed before any write


def test_second_run_refuses_existing_session(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 1, "name": "Alpha"}], mode="copied"
    )
    with pytest.raises(FileExistsError, match="already exists"):
        sessionize.create_sessions(
            cfg, parent, [{"start": 0, "end": 1, "name": "Alpha"}], mode="copied"
        )


def test_http_sessionize_endpoints(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    before = _snapshot_tree(parent)

    monkeypatch.setattr(
        web, "_allowed_source", lambda p: Path(p).expanduser().resolve()
    )

    srv = web.make_server(cfg, port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def get(path: str) -> tuple[int, bytes]:
        url = base + path
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def post(path: str, payload: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        status, body = get("/sessionize")
        assert status == 200
        assert b"sessionize" in body and b"/api/sessionize" in body

        qs = urllib.parse.urlencode({"path": str(parent)})
        status, body = get("/api/sessionize?" + qs)
        assert status == 200
        payload = json.loads(body)
        assert payload["count"] == 6
        assert [f["name"] for f in payload["frames"]] == CAPTURE_ORDER
        assert [r["name"] for r in payload["proposed"]] == ["alpha", "bravo"]
        assert payload["modes"] == ["copied", "referenced"]

        status, body = post(
            "/api/sessionize",
            {
                "path": str(parent),
                "mode": "copied",
                "ranges": [
                    {"start": 0, "end": 1, "name": "Alpha"},
                    {"start": 2, "end": 3, "name": "Bravo"},
                    {"start": 4, "end": 5, "name": "Charlie"},
                ],
            },
        )
        assert status == 200
        job_key = json.loads(body)["job"]
        assert job_key == f"sessionize:{parent.resolve()}"

        job: dict = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            status, body = get(
                "/api/job?" + urllib.parse.urlencode({"path": job_key})
            )
            assert status == 200
            job = json.loads(body)
            if job.get("state") in ("done", "error"):
                break
            time.sleep(0.05)
        assert job["state"] == "done", job
        assert job["op"] == "sessionize"
        assert [s["name"] for s in job["sessions"]] == ["alpha", "bravo", "charlie"]
        assert [s["count"] for s in job["sessions"]] == [2, 2, 2]
        assert all(s["source_mode"] == "copied" for s in job["sessions"])
        for made in job["sessions"]:
            assert load_session(made["path"]).name == made["name"]

        # A bad request lands as a job error, not a crash.
        status, body = post(
            "/api/sessionize",
            {
                "path": str(parent),
                "mode": "referenced",
                "ranges": [{"start": 0, "end": 9, "name": "Nope"}],
            },
        )
        assert status == 200
        bad_key = json.loads(body)["job"]
        bad_job: dict = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            status, body = get(
                "/api/job?" + urllib.parse.urlencode({"path": bad_key})
            )
            bad_job = json.loads(body)
            if bad_job.get("state") in ("done", "error"):
                break
            time.sleep(0.05)
        assert bad_job["state"] == "error"
        assert "outside the folder" in bad_job["error"]
    finally:
        srv.shutdown()
        srv.server_close()

    assert _snapshot_tree(parent) == before


def test_ranges_reject_fractional_or_text_bounds(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)

    with pytest.raises(TypeError, match="whole numbers"):
        sessionize.create_sessions(
            cfg, parent, [{"start": 0.9, "end": 2, "name": "A"}]
        )
    with pytest.raises(TypeError, match="whole numbers"):
        sessionize.create_sessions(
            cfg, parent, [{"start": 0, "end": "2", "name": "A"}]
        )
    assert not (tmp_path / "archive").exists()


def test_referenced_preview_protects_originals(fake_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    [made] = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Backlog"}], mode="referenced"
    )
    ref = load_session(made.path)
    (Path(ref.path) / "rejects" / "DSCF7001").write_text("no\n", encoding="utf-8")

    manifest = purge.rejected_manifest(ref)
    assert manifest["raw"] == 0
    assert manifest["files"] == 0
    assert manifest["originals_protected"] == 1
    with pytest.raises(RuntimeError, match="referenced session"):
        purge.delete_rejected(ref)


def test_sync_refuses_referenced_session(fake_exiftool, tmp_path: Path) -> None:
    from domestic_soul_sniper import sync

    parent = tmp_path / "card"
    _make_fixture(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    [made] = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Backlog"}], mode="referenced"
    )
    ref = load_session(made.path)
    with pytest.raises(sync.SyncError, match="referenced session"):
        sync.sync_session(ref, mode="push", root=tmp_path / "nas")
    assert not (tmp_path / "nas").exists()


# ---------------------------------------------------------------------------
# GSD-333: a JPG card works on the page endpoint and the copied create path
# ---------------------------------------------------------------------------

JPG_CAPTURE_TIMES = {
    "DSC01234.JPG": datetime(2024, 12, 26, 9, 0, 0),
    "DSC01235.JPG": datetime(2024, 12, 26, 9, 1, 30),
    "DSC01236.JPG": datetime(2024, 12, 26, 9, 2, 10),
    "DSC01237.JPG": datetime(2024, 12, 26, 13, 0, 0),
}

JPG_ORDER = ["DSC01234.JPG", "DSC01235.JPG", "DSC01236.JPG", "DSC01237.JPG"]


@pytest.fixture()
def jpg_exiftool(monkeypatch):
    """exiftool stub for a Sony NEX-5N JPG card."""

    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            dt = JPG_CAPTURE_TIMES.get(Path(p).name)
            if dt is None:
                continue
            out[str(p)] = {
                "DateTimeOriginal": dt.strftime("%Y:%m:%d %H:%M:%S"),
                "Model": "NEX-5N",
            }
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)


def _make_jpg_card(parent: Path) -> None:
    for name in JPG_ORDER:
        p = parent / "DCIM" / "100MSDCF" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-" + name.encode() + b"-" + b"x" * 1024)
    (parent / "DCIM" / "100MSDCF" / "notes.txt").write_text("not a frame", encoding="utf-8")


def test_jpg_card_lists_on_the_page_endpoint(jpg_exiftool, tmp_path: Path, monkeypatch) -> None:
    parent = tmp_path / "card"
    _make_jpg_card(parent)
    monkeypatch.setattr(web, "_allowed_source", lambda p: Path(p).expanduser().resolve())
    monkeypatch.setattr(sessionize, "thumb_cache_dir", lambda: tmp_path / "thumbs")

    srv = web.make_server(_cfg(tmp_path / "archive", tmp_path), port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def get(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(base + path, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        qs = urllib.parse.urlencode({"path": str(parent)})
        status, body = get("/api/sessionize?" + qs)
        assert status == 200, body[:300]
        payload = json.loads(body)
        assert payload["count"] == 4
        assert [f["name"] for f in payload["frames"]] == JPG_ORDER
        assert all(f["format"] == "JPG" and f["frame_class"] == "jpg" for f in payload["frames"])
        assert all(f["camera"] == "NEX-5N" for f in payload["frames"])
        assert all(f["dt_source"] == "exif" for f in payload["frames"])
        # one 3.5-hour gap splits the card into two proposed ranges
        assert [p["start"] for p in payload["proposed"]] == [0, 3]
        assert [g["split_index"] for g in payload["proposals"]] == [3]
        assert payload["modes"] == ["copied", "referenced"]

        # The thumbnail endpoint serves a JPG frame instead of 404ing.
        rel = "DCIM/100MSDCF/DSC01234.JPG"
        qs = urllib.parse.urlencode({"path": str(parent), "rel": rel})
        status, body = get("/api/sessionize/thumb?" + qs)
        assert status == 200
        assert body.startswith(b"\xff\xd8")

        # A relative path that escapes the folder is still refused.
        qs = urllib.parse.urlencode({"path": str(parent), "rel": "../../outside.jpg"})
        status, _body = get("/api/sessionize/thumb?" + qs)
        assert status == 404

        # A missing frame has no preview: the page's placeholder path (404).
        qs = urllib.parse.urlencode({"path": str(parent), "rel": "DCIM/100MSDCF/GONE.JPG"})
        status, _body = get("/api/sessionize/thumb?" + qs)
        assert status == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_jpg_card_copied_create_end_to_end(jpg_exiftool, tmp_path: Path) -> None:
    parent = tmp_path / "card"
    _make_jpg_card(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)
    before = _snapshot_tree(parent)

    [made] = sessionize.create_sessions(
        cfg,
        parent,
        [{"start": 0, "end": 2, "name": "Sony Walk"}],
        mode="copied",
    )
    sess = load_session(made.path)
    assert sess.name == "sony-walk"
    assert sess.source_mode == "copied"
    assert sess.camera == "NEX-5N"
    assert sess.counts["raw"] == 3
    assert sess.counts["imported_copied"] == 3
    copied = sorted(p.name for p in sess.raw_dir().iterdir())
    assert copied == [
        "20241226_090000_NEX-5N_DSC01234.JPG",
        "20241226_090130_NEX-5N_DSC01235.JPG",
        "20241226_090210_NEX-5N_DSC01236.JPG",
    ]
    src_hashes = {_sha256(parent / "DCIM/100MSDCF" / n) for n in JPG_ORDER[:3]}
    assert set(sess.checksums.values()) == src_hashes
    assert sorted(p.name for p in sess.list_raws()) == copied
    assert build_status(sess)["counts"]["raw"] == 3
    assert _snapshot_tree(parent) == before


def test_web_create_from_jpg_card_in_copied_mode(
    jpg_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page's create button (POST /api/sessionize) copies JPG ranges."""
    parent = tmp_path / "card"
    _make_jpg_card(parent)
    monkeypatch.setattr(
        web, "_allowed_source", lambda p: Path(p).expanduser().resolve()
    )
    cfg = _cfg(tmp_path / "archive", tmp_path)
    before = _snapshot_tree(parent)
    srv = web.make_server(cfg, port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        req = urllib.request.Request(
            base + "/api/sessionize",
            data=json.dumps({
                "path": str(parent),
                "mode": "copied",
                "ranges": [{"start": 0, "end": 1, "name": "Sony Walk"}],
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            job_key = json.loads(r.read())["job"]
        job: dict = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            qs = urllib.parse.urlencode({"path": job_key})
            with urllib.request.urlopen(base + "/api/job?" + qs, timeout=5) as r:
                job = json.loads(r.read())
            if job.get("state") in ("done", "error"):
                break
            time.sleep(0.05)
        assert job["state"] == "done", job
        [made] = job["sessions"]
        assert made["source_mode"] == "copied"
        assert made["count"] == 2
        sess = load_session(made["path"])
        assert sorted(p.name for p in sess.raw_dir().iterdir()) == [
            "20241226_090000_NEX-5N_DSC01234.JPG",
            "20241226_090130_NEX-5N_DSC01235.JPG",
        ]
    finally:
        srv.shutdown()
        srv.server_close()
    assert _snapshot_tree(parent) == before


def test_mixed_folder_lists_every_format_in_capture_order(
    fake_exiftool, jpg_exiftool, tmp_path: Path, monkeypatch
) -> None:
    """A folder with RAFs and JPGs lists both; the create path covers both."""

    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            name = Path(p).name
            dt = CAPTURE_TIMES.get(name) or JPG_CAPTURE_TIMES.get(name)
            if dt is None:
                continue
            out[str(p)] = {
                "DateTimeOriginal": dt.strftime("%Y:%m:%d %H:%M:%S"),
                "Model": "X-E3" if name.endswith(".RAF") else "NEX-5N",
            }
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)
    parent = tmp_path / "mixed"
    _make_fixture(parent)
    _make_jpg_card(parent)
    cfg = _cfg(tmp_path / "archive", tmp_path)

    frames = sessionize.list_frames(cfg, parent)
    assert len(frames) == 10
    assert {f["format"] for f in frames} == {"RAF", "JPG"}
    dts = [f["dt"] for f in frames]
    assert dts == sorted(dts)
    # the 2024 JPGs sort ahead of the 2026 RAFs: one list, capture order
    assert [f["name"] for f in frames[:4]] == JPG_ORDER
    assert [f["name"] for f in frames[4:]] == CAPTURE_ORDER[:6]

    [made] = sessionize.create_sessions(
        cfg, parent, [{"start": 0, "end": 2, "name": "Mixed"}], mode="copied"
    )
    sess = load_session(made.path)
    names = sorted(p.name for p in sess.raw_dir().iterdir())
    assert names == [
        "20241226_090000_NEX-5N_DSC01234.JPG",
        "20241226_090130_NEX-5N_DSC01235.JPG",
        "20241226_090210_NEX-5N_DSC01236.JPG",
    ]


def test_thumb_prefers_embedded_thumbnail_for_jpg(
    jpg_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from domestic_soul_sniper import proof as proof_mod

    parent = tmp_path / "card"
    _make_jpg_card(parent)
    monkeypatch.setattr(sessionize, "thumb_cache_dir", lambda: tmp_path / "thumbs")

    def fake_previews(inputs, output_dir, exiftool=None, tag="PreviewImage"):
        if tag != "ThumbnailImage":
            return [], list(inputs)
        out = []
        for src in inputs:
            dest = output_dir / f"{Path(src).stem}.jpg"
            dest.write_bytes(b"embedded-thumb")
            out.append(dest)
        return out, []

    monkeypatch.setattr(proof_mod, "extract_previews", fake_previews)
    thumb = sessionize.thumb_for(
        _cfg(tmp_path / "archive", tmp_path), parent, "DCIM/100MSDCF/DSC01234.JPG"
    )
    assert thumb is not None and thumb.is_file()
    assert thumb.read_bytes() == b"embedded-thumb"
    # missing file and escaping relative paths still return None
    cfg = _cfg(tmp_path / "archive", tmp_path)
    assert sessionize.thumb_for(cfg, parent, "DCIM/100MSDCF/NOPE.JPG") is None
    assert sessionize.thumb_for(cfg, parent, "../../outside.JPG") is None


def test_folder_without_stills_is_still_refused(jpg_exiftool, tmp_path: Path, monkeypatch) -> None:
    parent = tmp_path / "empty"
    parent.mkdir()
    (parent / "notes.txt").write_text("nothing here", encoding="utf-8")
    cfg = _cfg(tmp_path / "archive", tmp_path)
    with pytest.raises(FileNotFoundError):
        sessionize.list_frames(cfg, parent)
    with pytest.raises(PermissionError):
        web._allowed_source(parent)
