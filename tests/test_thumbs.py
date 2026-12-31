"""GSD-320: catalog thumbnails for /strip and On This Day.

Every thumbnail is keyed by the catalog row (source + relative path + size),
cached under ~/.cache/domestic-soul-sniper/thumbs, and never reads a path that
is not a catalog row.  The network and image-tool seams are stubbed here; the
real transport is covered by the live check in the ticket.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import proof, thumbs, web
from domestic_soul_sniper.catalog import init_catalog
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local

SOURCE = "Family Photos"
JPG_REL = "2021/09/2021-09-19T12-00-00_shot.jpg"
RAW_REL = "2021/09/2021-09-19T12-05-00_shot.RAF"
JPG_BYTES = b"\xff\xd8\xff\xe0 fake jpeg bytes for thumb tests \xff\xd9"
RAW_BYTES = b"II*\x00 fake raw bytes"


def _fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "nas" / SOURCE
    for rel, payload in ((JPG_REL, JPG_BYTES), (RAW_REL, RAW_BYTES)):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="lewinarchives",
        tools={},
    )
    return {"root": root, "db": db, "cfg": cfg}


def _stub_resizer(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, int]]:
    calls: list[tuple[Path, int]] = []

    def _fake(cfg: UserConfig, src: Path, dest: Path, edge: int) -> bool:
        calls.append((Path(src), int(edge)))
        dest.write_bytes(b"\xff\xd8" + b"thumb" + b"\xff\xd9")
        return True

    monkeypatch.setattr(thumbs, "_resize_jpeg", _fake)
    return calls


def _add_video(fixture: dict, rel: str = "2022/01/clip.mov", payload: bytes = b"fake mov bytes 0123456789") -> str:
    target = fixture["root"] / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    # A fresh top-level chunk plus a future dir mtime: the rescanner skips
    # chunks whose mtime has not moved past the last scan.
    future = time.time() + 10
    os.utime(target.parent, (future, future))
    scan_local(fixture["root"], fixture["db"], source=SOURCE)
    return rel


def _row_size(db: Path, rel: str) -> int:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT size_bytes FROM files WHERE source = ? AND relative_path = ?",
            (SOURCE, rel),
        ).fetchone()
    finally:
        conn.close()
    return int(row[0])


# ---------------------------------------------------------------------------
# Cache identity and path guard
# ---------------------------------------------------------------------------


def test_cache_key_is_sha256_of_source_path_size(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    size = _row_size(fixture["db"], JPG_REL)
    expected = hashlib.sha256(
        f"{SOURCE}|{JPG_REL}|{size}".encode()
    ).hexdigest()

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL)

    assert thumbs.thumb_key(SOURCE, JPG_REL, size) == expected
    cache_file = Path(result["path"])
    assert cache_file == thumbs.thumb_cache_dir() / f"{expected}.jpg"
    assert cache_file.is_file()
    meta = json.loads((thumbs.thumb_cache_dir() / f"{expected}.json").read_text())
    assert meta["source"] == SOURCE
    assert meta["relative_path"] == JPG_REL
    assert meta["size_bytes"] == size
    assert meta["edge"] == thumbs.THUMB_EDGE


def test_rejects_paths_that_are_not_catalog_rows(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)

    for bad in ("../secret.jpg", "/etc/passwd", "2021/09/../../x.jpg", ""):
        with pytest.raises(thumbs.ThumbRequestError):
            thumbs.thumb_for(fixture["cfg"], SOURCE, bad)

    with pytest.raises(thumbs.ThumbRequestError):
        thumbs.thumb_for(fixture["cfg"], SOURCE, "2021/09/not-in-catalog.jpg")

    with pytest.raises(thumbs.ThumbRequestError):
        thumbs.thumb_for(fixture["cfg"], "no such source", JPG_REL)


# ---------------------------------------------------------------------------
# Local hits, cache reuse, RAW previews
# ---------------------------------------------------------------------------


def test_local_jpg_is_resized_once_then_served_from_cache(
    tmp_path: Path, monkeypatch
) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    calls = _stub_resizer(monkeypatch)

    first = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL)
    assert first["content_type"] == "image/jpeg"
    assert first["body"].startswith(b"\xff\xd8")
    assert len(calls) == 1
    assert calls[0][1] == thumbs.THUMB_EDGE
    assert Path(calls[0][0]).name == Path(JPG_REL).name

    second = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL)
    assert second["path"] == first["path"]
    assert len(calls) == 1, "cached thumb must not be resized again"

    large = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL, edge=1024)
    assert large["path"] != first["path"]
    assert Path(large["path"]).name.endswith("-1024.jpg")
    assert len(calls) == 2
    assert calls[1][1] == 1024


def test_raw_uses_embedded_preview_and_falls_back_to_jpgfromraw(
    tmp_path: Path, monkeypatch
) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    calls = _stub_resizer(monkeypatch)
    tags: list[str] = []

    def _fake_extract(inputs, output_dir, exiftool=None, tag="PreviewImage"):
        tags.append(tag)
        output_dir.mkdir(parents=True, exist_ok=True)
        if tag == "PreviewImage":
            return [], list(inputs)
        out = output_dir / f"{inputs[0].stem}.jpg"
        out.write_bytes(b"\xff\xd8rawpreview\xff\xd9")
        return [out], []

    monkeypatch.setattr(proof, "extract_previews", _fake_extract)

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, RAW_REL)

    assert tags == ["PreviewImage", "JpgFromRaw"]
    assert result["content_type"] == "image/jpeg"
    assert len(calls) == 1
    meta = json.loads(Path(result["path"]).with_suffix(".json").read_text())
    assert meta["method"] == "embedded-preview"
    assert meta["tag"] == "JpgFromRaw"


def test_raw_without_preview_gets_placeholder_svg_and_log(
    tmp_path: Path, monkeypatch
) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    monkeypatch.setattr(
        proof, "extract_previews", lambda inputs, out, exiftool=None, tag="": ([], list(inputs))
    )

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, RAW_REL)

    assert result["content_type"].startswith("image/svg+xml")
    assert result["reason"] == "no_preview"
    body = result["body"].decode()
    assert Path(RAW_REL).name in body
    log = thumbs.thumb_cache_dir() / "placeholder-log.jsonl"
    entries = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    assert entries[-1]["reason"] == "no_preview"
    assert entries[-1]["relative_path"] == RAW_REL


def test_video_thumb_uses_extracted_frame(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    rel = _add_video(fixture)
    calls = _stub_resizer(monkeypatch)

    def _fake_frame(cfg: UserConfig, src: Path, work: Path):
        out = Path(work) / "video-frame.jpg"
        out.write_bytes(b"\xff\xd8frame\xff\xd9")
        return out, "ffmpeg-video"

    monkeypatch.setattr(thumbs, "_ffmpeg_video_frame", _fake_frame)

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, rel)

    assert result["content_type"] == "image/jpeg"
    assert result["placeholder"] is False
    assert len(calls) == 1
    assert Path(calls[0][0]).name == "video-frame.jpg"
    meta = json.loads(Path(result["path"]).with_suffix(".json").read_text())
    assert meta["method"] == "ffmpeg-video"


def test_video_without_frame_gets_placeholder(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    rel = _add_video(fixture)
    _stub_resizer(monkeypatch)
    monkeypatch.setattr(
        thumbs, "_ffmpeg_video_frame", lambda cfg, src, work: (None, None)
    )

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, rel)

    assert result["content_type"].startswith("image/svg+xml")
    assert result["reason"] == "no_preview"


def test_remote_video_thumb_splices_head_and_moov_ranges(
    tmp_path: Path, monkeypatch
) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    moov = (64).to_bytes(4, "big") + b"moov" + b"x" * 56
    payload = b"A" * 136 + moov
    assert len(payload) == 200
    rel = _add_video(fixture, payload=payload)
    _stub_resizer(monkeypatch)
    conn = sqlite3.connect(fixture["db"])
    conn.execute(
        "UPDATE scan_runs SET root_path = ? WHERE source = ?",
        ("/volume1/Family Photos/Unprocessed Photos", SOURCE),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(thumbs, "REMOTE_VIDEO_PULL_MAX_BYTES", 0)
    monkeypatch.setattr(thumbs, "VIDEO_HEAD_BYTES", 64)
    monkeypatch.setattr(thumbs, "VIDEO_TAIL_SIZES", (64,))
    ranges: list[tuple[int, int]] = []

    def _fake_read(host: str, remote_path: str, start: int, length: int, timeout: float = 120.0) -> bytes:
        ranges.append((start, length))
        return payload[start : start + length]

    monkeypatch.setattr(thumbs, "_remote_read_range", _fake_read)
    seen: dict[str, bytes] = {}

    def _fake_frame(cfg: UserConfig, src: Path, work: Path):
        seen["bytes"] = Path(src).read_bytes()
        out = Path(work) / "video-frame.jpg"
        out.write_bytes(b"\xff\xd8frame\xff\xd9")
        return out, "ffmpeg-video"

    monkeypatch.setattr(thumbs, "_ffmpeg_video_frame", _fake_frame)

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, rel)

    assert result["content_type"] == "image/jpeg"
    assert ranges == [(0, 64), (136, 64)]
    spliced = seen["bytes"]
    assert len(spliced) == 200
    assert spliced[:64] == payload[:64]
    assert spliced[136:144] == (64).to_bytes(4, "big") + b"moov"


def test_too_small_preview_is_placeholder(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    monkeypatch.setattr(proof, "jpeg_dimensions", lambda path: (96, 64))

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL)

    assert result["content_type"].startswith("image/svg+xml")
    assert result["reason"] == "too_small"


# ---------------------------------------------------------------------------
# Remote read-only pull (never a second cache, never admin)
# ---------------------------------------------------------------------------


def test_remote_pull_uses_configured_host_and_deletes_temp(
    tmp_path: Path, monkeypatch
) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    cfg = fixture["cfg"]
    # Make the recorded source root look remote: point the scan at a NAS path.
    conn = sqlite3.connect(fixture["db"])
    conn.execute(
        "UPDATE scan_runs SET root_path = ? WHERE source = ?",
        ("/volume1/Family Photos/Unprocessed Photos", SOURCE),
    )
    conn.commit()
    conn.close()

    pulled: list[tuple[str, str, Path]] = []

    def _fake_fetch(host: str, remote_path: str, dest: Path, timeout: float = 45.0) -> None:
        pulled.append((host, remote_path, Path(dest)))
        dest.write_bytes(b"\xff\xd8remote\xff\xd9")

    monkeypatch.setattr(thumbs, "_remote_fetch", _fake_fetch)

    result = thumbs.thumb_for(cfg, SOURCE, JPG_REL)

    assert result["content_type"] == "image/jpeg"
    assert len(pulled) == 1
    host, remote_path, temp_dest = pulled[0]
    assert host == "lewinarchives"
    assert remote_path == f"/volume1/Family Photos/Unprocessed Photos/{JPG_REL}"
    assert not temp_dest.exists(), "pulled original must be deleted after extraction"

    argv = thumbs._ssh_argv("lewinarchives", "/volume1/Family Photos/x y.jpg")
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert argv[-2] == "lewinarchives"
    assert "cat" in argv[-1] and "'/volume1/Family Photos/x y.jpg'" in argv[-1]


def test_remote_failure_gives_placeholder_not_error(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    conn = sqlite3.connect(fixture["db"])
    conn.execute(
        "UPDATE scan_runs SET root_path = ? WHERE source = ?",
        ("/volume1/Family Photos/Unprocessed Photos", SOURCE),
    )
    conn.commit()
    conn.close()

    def _boom(*_a, **_k):
        raise OSError("ssh failed")

    monkeypatch.setattr(thumbs, "_remote_fetch", _boom)

    result = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL)

    assert result["content_type"].startswith("image/svg+xml")
    assert result["reason"] == "fetch_failed"


# ---------------------------------------------------------------------------
# HTTP route + payload wiring + pages
# ---------------------------------------------------------------------------


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def test_web_thumb_route_and_strip_links(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    srv, base = _serve(fixture["cfg"])
    try:
        query = urllib.parse.urlencode({"source": SOURCE, "path": JPG_REL})
        resp = urllib.request.urlopen(f"{base}/api/thumb?{query}")
        assert resp.headers["Content-Type"] == "image/jpeg"
        assert resp.read().startswith(b"\xff\xd8")

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"{base}/api/thumb?{urllib.parse.urlencode({'source': SOURCE, 'path': '../x.jpg'})}"
            )
        assert excinfo.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"{base}/api/thumb?{urllib.parse.urlencode({'source': SOURCE, 'path': 'nope.jpg'})}"
            )
        assert excinfo.value.code == 400

        strip = json.loads(
            urllib.request.urlopen(f"{base}/api/strip?day=2021-09-19").read()
        )
        frames = [f for d in strip["days"] for f in d["frames"]]
        assert frames
        frame = next(f for f in frames if f["relative_path"] == JPG_REL)
        assert frame["thumb"].startswith("/api/thumb?")
        assert "source=Family+Photos" in frame["thumb"] or "source=Family%20Photos" in frame["thumb"]

        otd = json.loads(
            urllib.request.urlopen(f"{base}/api/on-this-day?month_day=09-19").read()
        )
        otd_frames = [f for y in otd["years"] for f in y["frames"]]
        otd_frame = next(f for f in otd_frames if f["relative_path"] == JPG_REL)
        assert otd_frame["links"]["thumb"].startswith("/api/thumb?")
        assert otd_frame["links"]["thumb_large"].endswith(f"edge={thumbs.LARGE_EDGE}")

        strip_page = urllib.request.urlopen(f"{base}/strip").read().decode()
        assert "/api/thumb" in strip_page and 'loading="lazy"' in strip_page
        today_page = urllib.request.urlopen(f"{base}/today").read().decode()
        assert "/api/thumb" in today_page and f"edge={thumbs.LARGE_EDGE}" in today_page
    finally:
        srv.shutdown()
        srv.server_close()


def test_web_sessionize_catalog_listing_and_create(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    srv, base = _serve(fixture["cfg"])
    try:
        listing = json.loads(
            urllib.request.urlopen(
                f"{base}/api/sessionize?"
                + urllib.parse.urlencode({"source": SOURCE, "prefix": "2021/09"})
            ).read()
        )
        assert [f["name"] for f in listing["frames"]] == [
            "2021-09-19T12-00-00_shot.jpg",
            "2021-09-19T12-05-00_shot.RAF",
        ]
        assert listing["source"] == SOURCE and listing["prefix"] == "2021/09"

        body = json.dumps(
            {
                "source": SOURCE,
                "prefix": "2021/09",
                "mode": "referenced",
                "ranges": [{"start": 0, "end": 1, "name": "catalog-test"}],
            }
        ).encode()
        created = json.loads(
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/sessionize",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
            ).read()
        )
        job = created["job"]
        state = ""
        for _ in range(100):
            payload = json.loads(
                urllib.request.urlopen(
                    f"{base}/api/job?path=" + urllib.parse.quote(job, safe="")
                ).read()
            )
            state = payload.get("state", "")
            if state in ("done", "error"):
                break
            time.sleep(0.1)
        assert state == "done", payload
        made_path = Path(payload["sessions"][0]["path"])
        assert made_path.is_dir()
        assert (made_path / "session.yaml").is_file()

        # Explicit-selection create: exactly the named frames, no ranges.
        body = json.dumps(
            {
                "source": SOURCE,
                "paths": [RAW_REL],
                "name": "explicit-test",
                "mode": "referenced",
            }
        ).encode()
        created = json.loads(
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/sessionize",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
            ).read()
        )
        job = created["job"]
        state = ""
        for _ in range(100):
            payload = json.loads(
                urllib.request.urlopen(
                    f"{base}/api/job?path=" + urllib.parse.quote(job, safe="")
                ).read()
            )
            state = payload.get("state", "")
            if state in ("done", "error"):
                break
            time.sleep(0.1)
        assert state == "done", payload
        assert payload["sessions"][0]["count"] == 1
        assert (Path(payload["sessions"][0]["path"]) / "session.yaml").is_file()
    finally:
        srv.shutdown()
        srv.server_close()


def test_parse_http_range() -> None:
    assert web._parse_http_range(None, 100) == (0, 99, False)
    assert web._parse_http_range("bytes=10-19", 100) == (10, 19, True)
    assert web._parse_http_range("bytes=90-", 100) == (90, 99, True)
    assert web._parse_http_range("bytes=-5", 100) == (95, 99, True)
    assert web._parse_http_range("garbage", 100) == (0, 99, False)
    with pytest.raises(ValueError):
        web._parse_http_range("bytes=200-", 100)


def test_web_video_route_streams_with_ranges(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    rel = _add_video(fixture, payload=b"0123456789abcdef")
    srv, base = _serve(fixture["cfg"])
    try:
        query = urllib.parse.urlencode({"source": SOURCE, "path": rel})
        resp = urllib.request.urlopen(f"{base}/api/video?{query}")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "video/quicktime"
        assert resp.headers["Accept-Ranges"] == "bytes"
        assert resp.read() == b"0123456789abcdef"

        req = urllib.request.Request(
            f"{base}/api/video?{query}", headers={"Range": "bytes=4-9"}
        )
        ranged = urllib.request.urlopen(req)
        assert ranged.status == 206
        assert ranged.headers["Content-Range"] == "bytes 4-9/16"
        assert ranged.read() == b"456789"

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"{base}/api/video?"
                + urllib.parse.urlencode({"source": SOURCE, "path": JPG_REL})
            )
        assert excinfo.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"{base}/api/video?"
                + urllib.parse.urlencode({"source": SOURCE, "path": "../x.mov"})
            )
        assert excinfo.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_web_thumb_bad_params_and_placeholder(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    monkeypatch.setattr(
        proof, "extract_previews", lambda inputs, out, exiftool=None, tag="": ([], list(inputs))
    )
    srv, base = _serve(fixture["cfg"])
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/thumb?" + urllib.parse.urlencode({"source": SOURCE}))
        assert excinfo.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"{base}/api/thumb?{urllib.parse.urlencode({'source': SOURCE, 'path': RAW_REL, 'edge': 'abc'})}"
            )
        assert excinfo.value.code == 400

        query = urllib.parse.urlencode({"source": SOURCE, "path": RAW_REL})
        resp = urllib.request.urlopen(f"{base}/api/thumb?{query}")
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("image/svg+xml")
        assert b"<svg" in resp.read()
    finally:
        srv.shutdown()
        srv.server_close()


def test_placeholder_svg_shows_escaped_filename() -> None:
    body = thumbs.placeholder_svg("a&b<c>.jpg", "no_preview").decode()
    assert "a&amp;b&lt;c&gt;.jpg" in body
    assert "<svg" in body


def test_thumb_url_encodes_parameters() -> None:
    url = thumbs.thumb_url("Family Photos", "2021/09/a b.jpg")
    parsed = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(parsed.query)
    assert parsed.path == "/api/thumb"
    assert q["source"] == ["Family Photos"]
    assert q["path"] == ["2021/09/a b.jpg"]
    assert "edge" not in q
    assert "edge=1024" in thumbs.thumb_url("s", "p.jpg", edge=1024)


def test_fullscreen_tier_and_edge_aware_budget() -> None:
    # The modal preview must be big enough to review full-screen on the 2160p/4K
    # boxes, and cannot be confined to the small-tile byte budget.
    assert thumbs.LARGE_EDGE >= 2048
    assert thumbs.MAX_EDGE >= thumbs.LARGE_EDGE
    assert thumbs.max_bytes_for(thumbs.THUMB_EDGE) == 200 * 1024
    assert thumbs.max_bytes_for(thumbs.LARGE_EDGE) == 1500 * 1024
    # A generic edge interpolates between the two tiers.
    mid = thumbs.max_bytes_for((thumbs.THUMB_EDGE + thumbs.LARGE_EDGE) // 2)
    assert thumbs.THUMB_EDGE * 1024 < mid < thumbs.max_bytes_for(thumbs.LARGE_EDGE)


def test_large_render_can_exceed_small_budget(tmp_path: Path, monkeypatch) -> None:
    # A 2560px JPEG larger than the small-tile 200KB budget must be served as a
    # real image, not rejected as too_big / turned into a placeholder.
    fixture = _fixture(tmp_path, monkeypatch)
    _stub_resizer(monkeypatch)
    big = b"\xff\xd8" + b"z" * (1400 * 1024)  # ~1.4 MB, over 200KB, under 1.5MB tier

    def _fake_big(cfg, src, dest, edge):
        dest.write_bytes(big)
        return True

    monkeypatch.setattr(thumbs, "_resize_jpeg", _fake_big)
    result = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL, edge=thumbs.LARGE_EDGE)
    assert result["content_type"] == "image/jpeg"
    assert result["placeholder"] is False
    assert result["body"] == big

    # The same payload at the small tier is over budget and would placeholder.
    def _fake_over(cfg, src, dest, edge):
        dest.write_bytes(b"\xff\xd8" + b"z" * (900 * 1024))  # 900KB, over 4x200KB=800KB
        return True

    monkeypatch.setattr(thumbs, "_resize_jpeg", _fake_over)
    small = thumbs.thumb_for(fixture["cfg"], SOURCE, JPG_REL, edge=thumbs.THUMB_EDGE)
    assert small["placeholder"] is True
    assert small["reason"] == "too_big"
