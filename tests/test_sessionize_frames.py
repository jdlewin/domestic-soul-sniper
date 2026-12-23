"""GSD-299: ordered frames and time-gap shoot proposals.

A synthetic card folder: 3 bursts in one day, mixing RAF, CR2, NEF and JPG,
with a stub exiftool and a stub preview extractor, so no camera files are
needed. Proves ordering, the ranked gaps, the 2 proposals, preview sizes,
threshold edges, the CLI + HTTP JSON, and that the source tree is untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import config as config_mod
from domestic_soul_sniper import import_card, proof, sessionize, web
from domestic_soul_sniper.config import UserConfig

# ---------------------------------------------------------------------------
# fixture card: 3 bursts on 2026-08-13
# ---------------------------------------------------------------------------

# relative path -> (capture time from exiftool, or None for no exif date)
EXIF_TIMES: dict[str, datetime | None] = {
    "DCIM/100FUJI/IMG_0001.RAF": datetime(2026, 8, 13, 9, 0, 0),     # burst A
    "IMG_0002.CR2": datetime(2026, 8, 13, 9, 1, 0),                  # burst A
    "IMG_0003.JPG": datetime(2026, 8, 13, 9, 2, 0),                  # burst A
    "DCIM/100FUJI/IMG_0004.NEF": datetime(2026, 8, 13, 13, 10, 0),   # burst B
    "IMG_0005.RAF": datetime(2026, 8, 13, 13, 20, 0),                # burst B
    "IMG_0006.JPG": datetime(2026, 8, 13, 13, 40, 0),                # burst B
    # filename-dated, no exif
    "20260813_172930_IMG_0007.JPG": None,                            # burst C
    "IMG_0008.JPG": datetime(2026, 8, 13, 17, 30, 0),                # burst C
    "IMG_0009.RAF": datetime(2026, 8, 13, 17, 31, 0),                # burst C
    # no exif, no date in the name -> falls back to the copy time (mtime)
    "IMG_0010.RAF": None,                                            # burst C
}

# Copy-time frame: its mtime is the only date it has.
COPY_TIME = datetime(2026, 8, 13, 17, 32, 0)

# (file stem, exiftool tag) -> preview pixel size the stub extractor writes.
# Missing keys mean "that file has no such embedded preview".
PREVIEWS: dict[tuple[str, str], tuple[int, int]] = {
    ("IMG_0001", "PreviewImage"): (1600, 1067),
    ("IMG_0002", "PreviewImage"): (1616, 1080),
    ("IMG_0004", "JpgFromRaw"): (3200, 2128),      # NEF: no PreviewImage
    ("IMG_0005", "PreviewImage"): (1600, 1067),
    # IMG_0009.RAF has no preview at all
    ("IMG_0010", "PreviewImage"): (1024, 683),
}

# JPG frames carry their own pixels: size per file name.
JPG_SIZES = {
    "IMG_0003.JPG": (4000, 3000),
    "20260813_172930_IMG_0007.JPG": (2048, 1365),
    "IMG_0006.JPG": (4000, 3000),
    "IMG_0008.JPG": (4000, 3000),
}

CAPTURE_ORDER = [
    "DCIM/100FUJI/IMG_0001.RAF",
    "IMG_0002.CR2",
    "IMG_0003.JPG",
    "DCIM/100FUJI/IMG_0004.NEF",
    "IMG_0005.RAF",
    "IMG_0006.JPG",
    "20260813_172930_IMG_0007.JPG",
    "IMG_0008.JPG",
    "IMG_0009.RAF",
    "IMG_0010.RAF",
]


def _jpeg(width: int, height: int) -> bytes:
    """Smallest bytes jpeg_dimensions() will read: SOI + APP0 + SOF0 + EOI."""
    app0 = (
        b"\xff\xe0" + (16).to_bytes(2, "big")
        + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    )
    sof0 = (
        b"\xff\xc0" + (11).to_bytes(2, "big")
        + b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        + b"\x01\x01\x11\x00"
    )
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_card(parent: Path) -> None:
    for rel in EXIF_TIMES:
        p = parent / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.name in JPG_SIZES:
            p.write_bytes(_jpeg(*JPG_SIZES[p.name]))
        else:
            p.write_bytes(b"raw:" + rel.encode() + b"-" + b"x" * 512)
    (parent / "notes.txt").write_text("not a frame", encoding="utf-8")
    # the copy-time frame
    stamp = COPY_TIME.timestamp()
    os.utime(parent / "IMG_0010.RAF", (stamp, stamp))


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file() and not p.is_symlink():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            out[rel] = "<DIR>"
    return out


@pytest.fixture()
def stub_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    by_name = {Path(rel).name: dt for rel, dt in EXIF_TIMES.items()}

    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            path = Path(p)
            dt = by_name.get(path.name)
            if dt is None:
                continue
            out[str(path)] = {
                "DateTimeOriginal": dt.strftime("%Y:%m:%d %H:%M:%S"),
                "Model": "X-E3",
            }
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)
    # only the tools named in cfg.tools exist, whatever the host has installed
    monkeypatch.setattr(sessionize, "_find_tool", lambda cfg, name: cfg.tools.get(name))


@pytest.fixture()
def stub_previews(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """Stub exiftool preview extraction. Records (count, tag) calls."""
    calls: list[tuple[int, str]] = []

    def _extract(inputs, output_dir, exiftool=None, tag="PreviewImage"):
        calls.append((len(inputs), tag))
        output_dir.mkdir(parents=True, exist_ok=True)
        produced: list[Path] = []
        missing: list[Path] = []
        for src in inputs:
            stem = Path(src).stem
            dims = PREVIEWS.get((stem, tag))
            if dims is None:
                missing.append(src)
                continue
            dest = output_dir / f"{stem}.jpg"
            dest.write_bytes(_jpeg(*dims))
            produced.append(dest)
        return produced, missing

    monkeypatch.setattr(proof, "extract_previews", _extract)
    return calls


def _cfg(tmp_path: Path, **overrides) -> UserConfig:
    kwargs: dict = {
        "creator": "t",
        "copyright": "",
        "contact": "",
        "archive_root": str(tmp_path / "archive"),
        "default_stock": "acros",
        "tools": {"exiftool": "fake-exiftool"},
        "catalog_path": str(tmp_path / "catalog.db"),
        "proxy_root": str(tmp_path / "proxies"),
    }
    kwargs.update(overrides)
    return UserConfig(**kwargs)


# ---------------------------------------------------------------------------
# ordering and per-frame records
# ---------------------------------------------------------------------------


def test_defaults_are_ninety_minutes() -> None:
    assert sessionize.DEFAULT_GAP_MINUTES == 90.0
    assert sessionize.DEFAULT_GAP_HOURS == 1.5
    assert sessionize.resolve_gap_minutes(UserConfig()) == 90.0
    assert sessionize.resolve_gap_minutes(UserConfig(sessionize_gap_minutes=45)) == 45.0
    assert sessionize.resolve_gap_minutes(UserConfig(), "30") == 30.0
    with pytest.raises(ValueError, match="greater than zero"):
        sessionize.resolve_gap_minutes(UserConfig(), 0)


def test_frame_list_orders_three_bursts_in_mixed_formats(
    stub_exiftool, tmp_path: Path
) -> None:
    card = tmp_path / "card"
    _make_card(card)
    cfg = _cfg(tmp_path)

    frames = sessionize.build_frame_list(cfg, card)

    assert [f["relative_path"] for f in frames] == CAPTURE_ORDER
    assert [f["index"] for f in frames] == list(range(len(CAPTURE_ORDER)))
    assert [f["format"] for f in frames] == [
        "RAF", "CR2", "JPG", "NEF", "RAF", "JPG", "JPG", "JPG", "RAF", "RAF",
    ]
    assert [f["frame_class"] for f in frames] == [
        "raw", "raw", "jpg", "raw", "raw", "jpg", "jpg", "jpg", "raw", "raw",
    ]
    assert all(f["source_path"] == str((card / f["relative_path"]).resolve()) for f in frames)
    assert all(f["size_bytes"] == (card / f["relative_path"]).stat().st_size for f in frames)
    assert all(f["camera"] == "X-E3" for f in frames)
    assert all(f["name"] == Path(f["relative_path"]).name for f in frames)
    assert all(f["stem"] == Path(f["relative_path"]).stem for f in frames)

    # capture datetime source: exif where the camera wrote one
    by_rel = {f["relative_path"]: f for f in frames}
    assert by_rel["DCIM/100FUJI/IMG_0001.RAF"]["dt"] == "2026-08-13T09:00:00"
    assert by_rel["DCIM/100FUJI/IMG_0001.RAF"]["dt_source"] == "exif"
    assert by_rel["DCIM/100FUJI/IMG_0004.NEF"]["dt_source"] == "exif"
    # filename stamp when exif is missing
    dated = by_rel["20260813_172930_IMG_0007.JPG"]
    assert dated["dt"] == "2026-08-13T17:29:30"
    assert dated["dt_source"] == "filename"
    # copy time (mtime) as the last resort
    copied = by_rel["IMG_0010.RAF"]
    assert copied["dt"] == COPY_TIME.strftime("%Y-%m-%dT%H:%M:%S")
    assert copied["dt_source"] == "copy"
    # a non-frame file is ignored
    assert "notes.txt" not in by_rel


def test_jpeg_dimensions_reads_sof_marker(tmp_path: Path) -> None:
    path = tmp_path / "p.jpg"
    path.write_bytes(_jpeg(1600, 1067))
    assert proof.jpeg_dimensions(path) == (1600, 1067)
    not_jpeg = tmp_path / "p.bin"
    not_jpeg.write_bytes(b"raw-bytes")
    assert proof.jpeg_dimensions(not_jpeg) is None
    assert proof.jpeg_dimensions(tmp_path / "missing.jpg") is None


# ---------------------------------------------------------------------------
# gaps and proposals
# ---------------------------------------------------------------------------


def test_two_largest_gaps_are_the_proposals(stub_exiftool, stub_previews, tmp_path: Path) -> None:
    card = tmp_path / "card"
    _make_card(card)
    cfg = _cfg(tmp_path)
    before = _snapshot_tree(card)

    payload = sessionize.sessionize_frames(
        cfg, card, work_dir=tmp_path / "work"
    )

    assert payload["count"] == 10
    assert payload["gap_minutes"] == 90.0
    assert payload["threshold_seconds"] == 5400
    assert payload["auto_split"] is False
    assert [f["relative_path"] for f in payload["frames"]] == CAPTURE_ORDER

    # every neighbouring pair is a gap, ranked largest first
    gaps = payload["gaps"]
    assert len(gaps) == 9
    assert [g["rank"] for g in gaps] == list(range(1, 10))
    assert [g["gap_seconds"] for g in gaps] == sorted(
        (g["gap_seconds"] for g in gaps), reverse=True
    )

    # burst A -> burst B (09:02 -> 13:10) is the biggest, B -> C the second
    proposals = payload["proposals"]
    assert len(proposals) == 2
    assert [p["rank"] for p in proposals] == [1, 2]
    assert proposals[0]["split_index"] == 3
    assert proposals[0]["after_dt"] == "2026-08-13T09:02:00"
    assert proposals[0]["before_dt"] == "2026-08-13T13:10:00"
    assert proposals[0]["gap_seconds"] == 4 * 3600 + 8 * 60
    assert proposals[1]["split_index"] == 6
    assert proposals[1]["after_dt"] == "2026-08-13T13:40:00"
    assert proposals[1]["before_dt"] == "2026-08-13T17:29:30"
    assert proposals[1]["gap_seconds"] == 3 * 3600 + 49 * 60 + 30
    assert all(p["above_threshold"] for p in proposals)
    # only those two gaps clear the threshold
    assert [g["rank"] for g in gaps if g["above_threshold"]] == [1, 2]

    assert payload["counts"] == {
        "frames": 10,
        "previews": 9,
        "no_preview": 1,
        "gaps": 9,
        "proposals": 2,
    }
    assert payload["work_dir"] == str((tmp_path / "work").resolve())
    assert payload["preview_dir"] == str((tmp_path / "work" / "previews").resolve())
    # the folder is only ever read
    assert _snapshot_tree(card) == before


def test_previews_record_size_and_method(stub_exiftool, stub_previews, tmp_path: Path) -> None:
    card = tmp_path / "card"
    _make_card(card)

    payload = sessionize.sessionize_frames(
        _cfg(tmp_path), card, work_dir=tmp_path / "work"
    )
    by_rel = {f["relative_path"]: f for f in payload["frames"]}

    raf = by_rel["DCIM/100FUJI/IMG_0001.RAF"]["preview"]
    assert (raf["width"], raf["height"], raf["method"]) == (1600, 1067, "embedded")
    assert Path(raf["path"]).is_file()
    assert Path(raf["path"]).parent == (tmp_path / "work" / "previews").resolve()

    cr2 = by_rel["IMG_0002.CR2"]["preview"]
    assert (cr2["width"], cr2["height"], cr2["method"]) == (1616, 1080, "embedded")

    # NEF had no PreviewImage, so JpgFromRaw is used
    nef = by_rel["DCIM/100FUJI/IMG_0004.NEF"]["preview"]
    assert (nef["width"], nef["height"], nef["method"]) == (3200, 2128, "jpg-from-raw")

    # a JPG frame is its own preview, copied into the cache folder
    jpg = by_rel["IMG_0003.JPG"]["preview"]
    assert (jpg["width"], jpg["height"], jpg["method"]) == (4000, 3000, "jpg")
    assert jpg["path"] != str((card / "IMG_0003.JPG").resolve())

    # no embedded preview and no RawTherapee: recorded as none, run still succeeds
    missing = by_rel["IMG_0009.RAF"]["preview"]
    assert missing is None
    assert any("no preview for IMG_0009.RAF" in w for w in payload["warnings"])


def test_rt_fallback_runs_only_for_raws_without_a_preview(
    stub_exiftool, stub_previews, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from domestic_soul_sniper.engines import rawtherapee as rt

    card = tmp_path / "card"
    _make_card(card)
    seen: list[list[str]] = []

    def fake_process(*, inputs, output_dir, pp3_files, **kwargs):
        seen.append([Path(p).name for p in inputs])
        output_dir.mkdir(parents=True, exist_ok=True)
        out = []
        for p in inputs:
            dest = output_dir / f"{Path(p).stem}.jpg"
            dest.write_bytes(_jpeg(800, 600))
            out.append(dest)
        return out

    monkeypatch.setattr(rt, "process", fake_process)
    cfg = _cfg(tmp_path, tools={"exiftool": "fake-exiftool", "rawtherapee-cli": "fake-rt"})

    payload = sessionize.sessionize_frames(cfg, card, work_dir=tmp_path / "work")
    by_rel = {f["relative_path"]: f for f in payload["frames"]}

    # only the one raw with no embedded preview went through RawTherapee
    assert seen == [["IMG_0009.RAF"]]
    hit = by_rel["IMG_0009.RAF"]["preview"]
    assert (hit["width"], hit["height"], hit["method"]) == (800, 600, "rt-fallback")
    # JPG frames and raws with a preview never touch RawTherapee
    assert by_rel["IMG_0003.JPG"]["preview"]["method"] == "jpg"
    assert by_rel["DCIM/100FUJI/IMG_0001.RAF"]["preview"]["method"] == "embedded"
    assert payload["counts"]["no_preview"] == 0
    assert payload["warnings"] == []


def test_gap_threshold_edges() -> None:
    def frame(i: int, dt: str) -> dict:
        return {"index": i, "dt": dt, "relative_path": f"{i}.RAF", "name": f"{i}.RAF"}

    # 09:00 -> 10:30 is exactly 90 minutes: not a split
    exact = [frame(0, "2026-08-13T09:00:00"), frame(1, "2026-08-13T10:30:00")]
    gaps = sessionize.time_gaps(exact, 90)
    assert gaps[0]["gap_seconds"] == 5400
    assert gaps[0]["above_threshold"] is False
    assert sessionize.split_proposals(exact, 90) == []

    # one second past the threshold is a split
    over = [frame(0, "2026-08-13T09:00:00"), frame(1, "2026-08-13T10:30:01")]
    proposals = sessionize.split_proposals(over, 90)
    assert [p["split_index"] for p in proposals] == [1]
    assert proposals[0]["gap_seconds"] == 5401

    # a higher threshold turns the same gap back into "not a split"
    assert sessionize.split_proposals(over, 91) == []

    # zero and negative gaps stay in the ranked list but are never proposed
    weird = [
        frame(0, "2026-08-13T09:00:00"),
        frame(1, "2026-08-13T09:00:00"),
        frame(2, "2026-08-13T08:00:00"),
    ]
    weird_gaps = sessionize.time_gaps(weird, 1)
    assert [g["gap_seconds"] for g in weird_gaps] == [0, -3600]
    assert all(not g["above_threshold"] for g in weird_gaps)


def test_duplicate_stems_are_extracted_one_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files with the same stem must not overwrite each other's preview."""
    card = tmp_path / "card"
    (card / "a").mkdir(parents=True)
    (card / "b").mkdir(parents=True)
    p1 = card / "a" / "DSCF0001.RAF"
    p2 = card / "b" / "DSCF0001.RAF"
    p1.write_bytes(b"one")
    p2.write_bytes(b"two")

    def fake_extract(inputs, output_dir, exiftool=None, tag="PreviewImage"):
        dest = output_dir / f"{Path(inputs[0]).stem}.jpg"
        dest.write_bytes(_jpeg(100, 50) + Path(inputs[0]).read_bytes())
        return [dest], []

    monkeypatch.setattr(proof, "extract_previews", fake_extract)
    got = sessionize._extract_with_tag(
        [p1, p2], tmp_path / "stage", "fake-exiftool", "PreviewImage"
    )
    assert set(got) == {p1, p2}
    assert got[p1].read_bytes().endswith(b"one")
    assert got[p2].read_bytes().endswith(b"two")


def test_work_dir_inside_source_is_refused(stub_exiftool, tmp_path: Path) -> None:
    card = tmp_path / "card"
    _make_card(card)
    before = _snapshot_tree(card)
    with pytest.raises(ValueError, match="outside the read-only source"):
        sessionize.sessionize_frames(
            _cfg(tmp_path), card, work_dir=card / "cache"
        )
    assert _snapshot_tree(card) == before


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_config_round_trip_keeps_gap_minutes(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    cfg = UserConfig(sessionize_gap_minutes=45.0)
    config_mod.save_config(cfg, path)
    loaded = config_mod.load_config(path)
    assert loaded is not None
    assert loaded.sessionize_gap_minutes == 45.0
    # an older config file with no such key gets the documented default
    path.write_text("creator: t\n", encoding="utf-8")
    loaded = config_mod.load_config(path)
    assert loaded is not None
    assert loaded.sessionize_gap_minutes == 90.0


# ---------------------------------------------------------------------------
# CLI and HTTP: same JSON, both ways
# ---------------------------------------------------------------------------


def test_cli_sessionize_frames_prints_json(
    stub_exiftool,
    stub_previews,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from domestic_soul_sniper import cli

    card = tmp_path / "card"
    _make_card(card)
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli, "require_config", lambda: cfg)
    before = _snapshot_tree(card)

    rc = cli.main([
        "sessionize-frames", str(card),
        "--gap-minutes", "90",
        "--work-dir", str(tmp_path / "work"),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["count"] == 10
    assert payload["gap_minutes"] == 90.0
    assert [f["relative_path"] for f in payload["frames"]] == CAPTURE_ORDER
    assert [p["split_index"] for p in payload["proposals"]] == [3, 6]
    assert payload["auto_split"] is False

    # a different threshold on the command line gives a different proposal list
    rc = cli.main([
        "sessionize-frames", str(card),
        "--gap-minutes", "300",
        "--work-dir", str(tmp_path / "work2"),
        "--json",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["proposals"] == []

    # plain text mode prints the same facts without JSON
    rc = cli.main([
        "sessionize-frames", str(card),
        "--work-dir", str(tmp_path / "work3"),
        "--no-previews",
    ])
    assert rc == 0
    text = capsys.readouterr().out
    assert "10 frames in" in text
    assert "PROPOSED SPLIT" in text
    assert "IMG_0004.NEF" in text

    # --no-previews also means no preview extraction call for that run
    assert _snapshot_tree(card) == before


def test_http_sessionize_frames_endpoints(
    stub_exiftool,
    stub_previews,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = tmp_path / "card"
    _make_card(card)
    cfg = _cfg(tmp_path)
    before = _snapshot_tree(card)

    monkeypatch.setattr(web, "_allowed_source", lambda p: Path(p).expanduser().resolve())
    monkeypatch.setattr(sessionize, "DEFAULT_SESSIONIZE_WORK", tmp_path / "work")

    srv = web.make_server(cfg, port=0)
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
        # the GSD-299 backend endpoint: all formats, previews, ranked gaps
        qs = urllib.parse.urlencode({"path": str(card), "gap_minutes": "90"})
        status, body = get("/api/sessionize/frames?" + qs)
        assert status == 200
        payload = json.loads(body)
        assert payload["count"] == 10
        assert [f["relative_path"] for f in payload["frames"]] == CAPTURE_ORDER
        assert [p["split_index"] for p in payload["proposals"]] == [3, 6]
        assert payload["gap_minutes"] == 90.0
        by_rel = {f["relative_path"]: f for f in payload["frames"]}
        assert by_rel["IMG_0002.CR2"]["preview"]["width"] == 1616
        assert by_rel["IMG_0003.JPG"]["dt_source"] == "exif"

        # the page endpoint now shares the one frame list (GSD-333): every
        # format, same order as the backend, RAF behaviour unchanged.
        qs = urllib.parse.urlencode({"path": str(card)})
        status, body = get("/api/sessionize?" + qs)
        assert status == 200
        page = json.loads(body)
        assert page["gap_minutes"] == 90.0
        assert page["gap_hours"] == 1.5
        assert page["count"] == 10
        assert [f["relative_path"] for f in page["frames"]] == CAPTURE_ORDER
        assert {f["format"] for f in page["frames"]} == {"RAF", "CR2", "NEF", "JPG"}
        assert {f["relative_path"] for f in page["frames"] if f["frame_class"] == "raw"} == {
            "DCIM/100FUJI/IMG_0001.RAF",
            "IMG_0002.CR2",
            "DCIM/100FUJI/IMG_0004.NEF",
            "IMG_0005.RAF",
            "IMG_0009.RAF",
            "IMG_0010.RAF",
        }
        assert [p["split_index"] for p in page["proposals"]] == [3, 6]
        assert isinstance(page["gaps"], list) and page["gaps"]
        assert [g["rank"] for g in page["gaps"]] == list(range(1, len(page["gaps"]) + 1))
        assert all("dt_source" in f and "size_bytes" in f for f in page["frames"])
    finally:
        srv.shutdown()
        srv.server_close()

    assert _snapshot_tree(card) == before


def test_failed_preview_move_warns_and_keeps_going(
    stub_exiftool, stub_previews, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failed move must only warn; the other frames still get previews."""
    card = tmp_path / "card"
    _make_card(card)
    real_move = shutil.move
    blown = {"done": False}

    def flaky_move(src, dst):
        if not blown["done"]:
            blown["done"] = True
            raise OSError("disk full")
        return real_move(src, dst)

    monkeypatch.setattr(sessionize.shutil, "move", flaky_move)
    payload = sessionize.sessionize_frames(
        _cfg(tmp_path), card, work_dir=tmp_path / "work"
    )
    assert blown["done"]
    assert any("disk full" in w for w in payload["warnings"])
    assert payload["counts"]["no_preview"] >= 1
    assert payload["counts"]["previews"] >= 1


def test_two_runs_for_one_folder_use_separate_stage_folders(
    stub_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests for one folder must not share a staging folder."""
    card = tmp_path / "card"
    _make_card(card)
    stage_dirs: list[Path] = []

    def _extract(inputs, output_dir, exiftool=None, tag="PreviewImage"):
        stage_dirs.append(Path(output_dir))
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        produced: list[Path] = []
        for src in inputs:
            stem = Path(src).stem
            dims = PREVIEWS.get((stem, tag))
            if dims is None:
                continue
            dest = Path(output_dir) / f"{stem}.jpg"
            dest.write_bytes(_jpeg(*dims))
            produced.append(dest)
        return produced, []

    monkeypatch.setattr(proof, "extract_previews", _extract)
    work = tmp_path / "work"
    sessionize.sessionize_frames(_cfg(tmp_path), card, work_dir=work)
    first = len(stage_dirs)
    sessionize.sessionize_frames(_cfg(tmp_path), card, work_dir=work)
    run_one, run_two = stage_dirs[:first], stage_dirs[first:]
    assert run_one and run_two
    assert set(run_one).isdisjoint(run_two)
    # nothing stale left behind in the preview folder
    leftovers = [p for p in (work / "previews").iterdir() if p.name.startswith("_stage")]
    assert leftovers == []
