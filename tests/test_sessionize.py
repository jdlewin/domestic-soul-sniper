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
