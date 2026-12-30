"""GSD-88: machine sharpness hints on catalog rows, library sort and badge.

Scores are suggestions only.  A row keeps its cull mark untouched, unscored
rows sort last, and the "looks soft" badge comes from the configured threshold.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from domestic_soul_sniper import cli, sharpness, snapshot, web
from domestic_soul_sniper.catalog import (
    SCHEMA_VERSION,
    SHARPNESS_SOFT_THRESHOLD,
    catalog_library,
    init_catalog,
    set_cull_mark,
    set_sharpness,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local

SOURCE = "Family Photos"
FIXTURE_PATHS = (
    "2021/2021-09/2021-09-19T12-00-00_a.jpg",
    "2021/2021-09/2021-09-19T12-05-00_b.jpg",
    "2021/2021-09/2021-09-20T09-00-00_c.jpg",
    "2020/2020-09/2020-09-19T08-00-00_d.jpg",
)
REL_A, REL_B, REL_C, REL_D = FIXTURE_PATHS


def _fixture(tmp_path: Path) -> dict:
    root = tmp_path / "nas" / SOURCE
    for index, rel in enumerate(FIXTURE_PATHS):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * (200 + index))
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


def _row(db: Path, rel: str) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT sharpness, sharpness_at, sharpness_backend, cull_state "
            "FROM files WHERE source = ? AND relative_path = ?",
            (SOURCE, rel),
        ).fetchone()
    finally:
        conn.close()
    return dict(row)


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# Schema and storage
# ---------------------------------------------------------------------------


def test_schema_v5_has_sharpness_columns(tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    result = init_catalog(db)
    assert result["schema_version"] == SCHEMA_VERSION >= 5
    conn = sqlite3.connect(db)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    finally:
        conn.close()
    assert {"sharpness", "sharpness_at", "sharpness_backend"} <= cols


def test_set_sharpness_stores_hint_without_touching_cull_mark(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    set_cull_mark(db, source=SOURCE, relative_path=REL_A, state="reject", mark_source="library")

    stored = set_sharpness(
        db,
        source=SOURCE,
        relative_path=REL_A,
        score=42.12345,
        backend="ffmpeg",
        scored_at="2026-12-23T08:00:00Z",
    )
    assert stored == {
        "source": SOURCE,
        "relative_path": REL_A,
        "sharpness": 42.123,
        "sharpness_at": "2026-12-23T08:00:00Z",
        "sharpness_backend": "ffmpeg",
    }
    row = _row(db, REL_A)
    assert row["sharpness"] == 42.123
    assert row["sharpness_at"] == "2026-12-23T08:00:00Z"
    assert row["sharpness_backend"] == "ffmpeg"
    assert row["cull_state"] == "reject", "a score never changes a cull mark"
    assert _row(db, REL_B)["sharpness"] is None


def test_set_sharpness_rejects_bad_rows_and_values(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    with pytest.raises(ValueError, match="bad catalog path"):
        set_sharpness(db, source=SOURCE, relative_path="../x.jpg", score=10)
    with pytest.raises(ValueError, match="not a catalog row"):
        set_sharpness(db, source=SOURCE, relative_path="2021/2021-09/nope.jpg", score=10)
    for bad in (-1, float("nan"), float("inf"), "sharp"):
        with pytest.raises(ValueError, match="sharpness score"):
            set_sharpness(db, source=SOURCE, relative_path=REL_A, score=bad)


# ---------------------------------------------------------------------------
# Score math and tool backends
# ---------------------------------------------------------------------------


def _gray(width: int, height: int, value=0, *, amplitude: int = 0) -> bytes:
    out = bytearray()
    for y in range(height):
        for x in range(width):
            v = value + (amplitude if (x + y) % 2 == 0 else 0)
            out.append(max(0, min(255, v)))
    return bytes(out)


def test_laplacian_variance_is_zero_on_flat_and_positive_on_edges() -> None:
    assert sharpness.laplacian_variance(_gray(16, 16, 100), 16, 16) == 0.0
    striped = _gray(16, 16, 0, amplitude=255)
    assert sharpness.laplacian_variance(striped, 16, 16) > 1000
    with pytest.raises(sharpness.SharpnessError):
        sharpness.laplacian_variance(b"short", 16, 16)


def test_score_image_prefers_magick_and_scales_normalised_fx() -> None:
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=b"0.04\n", stderr=b"")

    # Use a real temporary file so the is_file check passes.
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as handle:
        handle.write(b"\xff\xd8x")
        path = Path(handle.name)
    try:
        result = sharpness.score_image(
            None,
            path,
            runner=runner,
            which=lambda name: "/opt/magick" if name == "magick" else None,
        )
    finally:
        path.unlink()
    assert result == {"score": round((0.04 * 255.0) ** 2, 3), "backend": "magick"}
    assert calls and calls[0][0] == "/opt/magick" and "Laplacian:0" in calls[0]


def test_score_image_falls_back_to_ffmpeg_when_magick_missing_or_fails() -> None:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as handle:
        handle.write(b"\xff\xd8x")
        path = Path(handle.name)
    raw = _gray(sharpness.FFMPEG_EDGE, sharpness.FFMPEG_EDGE, 0, amplitude=255)

    def runner(cmd, **kwargs):
        if "magick" in str(cmd[0]) or "convert" in str(cmd[0]):
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom")
        return SimpleNamespace(returncode=0, stdout=raw, stderr=b"")

    try:
        result = sharpness.score_image(
            None,
            path,
            runner=runner,
            which=lambda name: {"magick": "/bad/magick", "ffmpeg": "/good/ffmpeg"}.get(name),
        )
    finally:
        path.unlink()
    assert result["backend"] == "ffmpeg"
    assert result["score"] == round(
        sharpness.laplacian_variance(raw, sharpness.FFMPEG_EDGE, sharpness.FFMPEG_EDGE), 3
    )
    assert result["score"] > 0


def test_score_image_reports_when_no_tool_exists(tmp_path: Path) -> None:
    image = tmp_path / "proof.jpg"
    image.write_bytes(b"\xff\xd8x")
    with pytest.raises(sharpness.SharpnessUnavailable, match="no scoring tool found"):
        sharpness.score_image(None, image, which=lambda name: None)
    with pytest.raises(sharpness.SharpnessError, match="proof image not found"):
        sharpness.score_image(None, tmp_path / "missing.jpg", which=lambda name: None)


def test_scoring_backend_prefers_magick_then_convert_then_ffmpeg() -> None:
    assert sharpness.scoring_backend(
        None, which=lambda name: {"magick": "/m", "convert": "/c", "ffmpeg": "/f"}.get(name)
    ) == ("magick", "/m")
    assert sharpness.scoring_backend(
        None, which=lambda name: {"convert": "/c", "ffmpeg": "/f"}.get(name)
    ) == ("convert", "/c")
    assert sharpness.scoring_backend(
        None, which=lambda name: {"ffmpeg": "/f"}.get(name)
    ) == ("ffmpeg", "/f")
    assert sharpness.scoring_backend(None, which=lambda name: None) is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_scores_a_generated_image_and_finds_blurrier_lower(tmp_path: Path) -> None:
    """Real tool smoke: a sharp checkerboard beats a blurry one."""
    ffmpeg = shutil.which("ffmpeg")
    sharp_png = tmp_path / "sharp.png"
    soft_png = tmp_path / "soft.png"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=128x128", "-frames:v", "1", str(sharp_png)],
        check=True,
    )
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=128x128,boxblur=8:8", "-frames:v", "1", str(soft_png)],
        check=True,
    )
    cfg = UserConfig(tools={})
    sharp = sharpness.score_image(cfg, sharp_png, which=shutil.which)
    soft = sharpness.score_image(cfg, soft_png, which=shutil.which)
    assert sharp["backend"] == "ffmpeg"
    assert sharp["score"] > soft["score"]


# ---------------------------------------------------------------------------
# Catalog batch scoring and library sort / badge
# ---------------------------------------------------------------------------


def test_score_catalog_scores_a_bounded_batch_and_skips_scored(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    calls: list[str] = []

    def fake_score_row(cfg, row, **kwargs):
        calls.append(row["relative_path"])
        return {"score": 50.0 + len(calls), "backend": "ffmpeg", "used": "preview"}

    monkeypatch.setattr(sharpness, "score_row", fake_score_row)
    monkeypatch.setattr(sharpness, "scoring_backend", lambda cfg, which=None: ("ffmpeg", "/f"))

    first = sharpness.score_catalog(fixture["cfg"], db_path=db, month="2021-09", limit=2)
    assert first["scored"] == 2 and first["failed"] == []
    assert first["backend"] == "ffmpeg"
    assert calls == [REL_A, REL_B]
    assert catalog_library(db, month="2021-09", sort="softest")["frames"][0]["sharpness"] is not None
    assert _row(db, calls[0])["sharpness_at"]

    # A second run with the same scope picks up the remaining unscored row.
    second = sharpness.score_catalog(fixture["cfg"], db_path=db, month="2021-09", limit=2)
    assert second["scored"] == 1
    assert len(calls) == 3

    again = sharpness.score_catalog(fixture["cfg"], db_path=db, month="2021-09", limit=2)
    assert again["scored"] == 0 and again["attempted"] == 0


def test_score_catalog_reports_row_failures_and_rescore(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    set_sharpness(db, source=SOURCE, relative_path=REL_A, score=999.0, backend="magick")

    def flaky(cfg, row, **kwargs):
        if row["relative_path"] == REL_B:
            raise sharpness.SharpnessError("no proof image")
        return {"score": 12.0, "backend": "ffmpeg", "used": "preview"}

    monkeypatch.setattr(sharpness, "score_row", flaky)
    monkeypatch.setattr(sharpness, "scoring_backend", lambda cfg, which=None: ("ffmpeg", "/f"))

    payload = sharpness.score_catalog(fixture["cfg"], db_path=db, limit=4, rescore=True)
    assert payload["scored"] == 3
    assert [f["relative_path"] for f in payload["failed"]] == [REL_B]
    assert _row(db, REL_A)["sharpness"] == 12.0
    assert "looks soft" in sharpness.format_score_summary(payload)


def test_score_catalog_refuses_when_no_tool(tmp_path: Path, monkeypatch) -> None:
    fixture = _fixture(tmp_path)
    monkeypatch.setattr(sharpness, "scoring_backend", lambda cfg, which=None: None)
    with pytest.raises(sharpness.SharpnessUnavailable):
        sharpness.score_catalog(fixture["cfg"], db_path=fixture["db"])


def test_library_sorts_by_sharpness_and_flags_looks_soft(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    set_sharpness(db, source=SOURCE, relative_path=REL_A, score=300.0, backend="ffmpeg")
    set_sharpness(db, source=SOURCE, relative_path=REL_C, score=40.0, backend="ffmpeg")

    softest = catalog_library(db, sort="softest", soft_threshold=100.0)
    order = [f["relative_path"] for f in softest["frames"]]
    assert order[:2] == [REL_C, REL_A], "lowest score first"
    assert set(order[2:]) == {REL_B, REL_D}, "unscored rows sort last"
    frames = {f["relative_path"]: f for f in softest["frames"]}
    assert frames[REL_C]["looks_soft"] is True
    assert frames[REL_A]["looks_soft"] is False
    assert frames[REL_B]["looks_soft"] is False
    assert softest["sort"] == "softest"
    assert softest["soft_threshold"] == 100.0

    sharpest = catalog_library(db, sort="sharpest")
    assert [f["relative_path"] for f in sharpest["frames"]][:2] == [REL_A, REL_C]

    default = catalog_library(db)
    assert default["sort"] == "date"
    assert [f["relative_path"] for f in default["frames"]][:2] == [REL_D, REL_A]

    with pytest.raises(ValueError, match="sort wants"):
        catalog_library(db, sort="random")


# ---------------------------------------------------------------------------
# Snapshot keeps scores and merges newest
# ---------------------------------------------------------------------------


def test_snapshot_round_trip_keeps_sharpness_and_newest_wins_merge(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    set_sharpness(
        db, source=SOURCE, relative_path=REL_A, score=55.5, backend="ffmpeg",
        scored_at="2026-12-23T08:00:00Z",
    )
    snap = tmp_path / "snap"
    snapshot.create_snapshot(db, snap, snapshot_id="20261223T080500Z")
    restored = tmp_path / "restored.db"
    snapshot.restore_snapshot(snap, restored)
    assert _row(restored, REL_A)["sharpness"] == 55.5
    assert _row(restored, REL_A)["sharpness_backend"] == "ffmpeg"

    older = {
        "source": SOURCE, "relative_path": REL_A, "updated_at": "2026-12-23T08:00:00Z",
        "sharpness": 10.0, "sharpness_at": "2026-12-23T08:00:00Z", "sharpness_backend": "magick",
    }
    newer = {
        "source": SOURCE, "relative_path": REL_A, "updated_at": "2026-12-23T07:00:00Z",
        "sharpness": 20.0, "sharpness_at": "2026-12-23T09:00:00Z", "sharpness_backend": "ffmpeg",
    }
    unscored = {"source": SOURCE, "relative_path": REL_A, "updated_at": "2026-12-23T10:00:00Z"}
    (merged,) = snapshot.merge_file_rows((older, unscored))
    assert merged["sharpness"] == 10.0, "an unscored row never clears a score"
    (merged,) = snapshot.merge_file_rows((newer, older))
    assert merged["sharpness"] == 20.0 and merged["sharpness_at"] == "2026-12-23T09:00:00Z"


# ---------------------------------------------------------------------------
# Web: sort param, threshold, page controls and soft badge
# ---------------------------------------------------------------------------


def test_web_library_sort_and_looks_soft_badge(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    set_sharpness(db, source=SOURCE, relative_path=REL_C, score=25.0, backend="ffmpeg")
    set_sharpness(db, source=SOURCE, relative_path=REL_A, score=500.0, backend="ffmpeg")
    fixture["cfg"].sharpness_soft_threshold = 80.0
    srv, base = _serve(fixture["cfg"])
    try:
        payload = json.loads(
            urllib.request.urlopen(f"{base}/api/library?sort=softest").read()
        )
        assert payload["sort"] == "softest"
        assert payload["soft_threshold"] == 80.0
        assert payload["frames"][0]["relative_path"] == REL_C
        assert payload["frames"][0]["looks_soft"] is True
        assert payload["frames"][0]["thumb"].startswith("/api/thumb?")
        # The route reads the configured threshold; default sort is date.
        default = json.loads(urllib.request.urlopen(f"{base}/api/library").read())
        assert default["soft_threshold"] == 80.0
        assert default["sort"] == "date"
        assert SHARPNESS_SOFT_THRESHOLD == 100.0

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/library?sort=sideways")
        assert excinfo.value.code == 400

        html = urllib.request.urlopen(f"{base}/").read().decode()
        assert 'id="lib-sort"' in html
        assert "softest first" in html and "sharpest first" in html
        assert "looks soft" in html
        assert "lib-sort" in html and "f.looks_soft" in html
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_ffmpeg_keeps_photo_shape_and_uses_probed_size() -> None:
    assert sharpness._fit_dims(1024, 768, 512) == (512, 384)
    assert sharpness._fit_dims(800, 1200, 512) == (341, 512)
    assert sharpness._fit_dims(100, 80, 512) == (100, 80)

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as handle:
        handle.write(b"\xff\xd8x")
        path = Path(handle.name)
    cmds: list[list[str]] = []
    raw = _gray(512, 384, 0, amplitude=255)

    def runner(cmd, **kwargs):
        cmds.append(list(cmd))
        if str(cmd[0]).endswith("ffprobe"):
            return SimpleNamespace(returncode=0, stdout=b"1024,768\n", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=raw, stderr=b"")

    try:
        score = sharpness._ffmpeg_score(
            "/usr/local/bin/ffmpeg", path, runner, cfg=UserConfig(tools={"ffprobe": "/usr/local/bin/ffprobe"})
        )
    finally:
        path.unlink()
    assert score == round(sharpness.laplacian_variance(raw, 512, 384), 3)
    scale = next(arg for arg in cmds[-1] if str(arg).startswith("scale="))
    assert scale.startswith("scale=512:384:"), "shape kept, not stretched to a square"


def test_configured_soft_line_reaches_summary_and_video_is_skipped(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "nas" / SOURCE
    for index, rel in enumerate(FIXTURE_PATHS):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * (200 + index))
    clip = root / "2021/2021-09/2021-09-21T10-00-00_clip.mp4"
    clip.write_bytes(b"\x00" * 512)
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    assert catalog_library(db, frame_class="video")["total"] == 1

    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        tools={},
        sharpness_soft_threshold=42.0,
    )
    calls: list[str] = []

    def fake_score_row(cfg_, row, **kwargs):
        calls.append(row["relative_path"])
        return {"score": 50.0, "backend": "ffmpeg", "used": "preview"}

    monkeypatch.setattr(sharpness, "score_row", fake_score_row)
    monkeypatch.setattr(sharpness, "scoring_backend", lambda cfg, which=None: ("ffmpeg", "/f"))
    payload = sharpness.score_catalog(cfg, db_path=db, limit=10)
    assert payload["soft_threshold"] == 42.0
    assert payload["scored"] == 4
    assert all(not name.endswith(".mp4") for name in calls)
    summary = sharpness.format_score_summary(payload)
    assert "soft<42.0" in summary
    with pytest.raises(ValueError, match="photos, not video"):
        sharpness.score_catalog(cfg, db_path=db, frame_class="video")


def test_config_reader_keeps_float_finite_and_defaults(tmp_path: Path) -> None:
    from domestic_soul_sniper import config as config_module

    assert config_module._as_float("55", 100.0) == 55.0
    assert config_module._as_float("nan", 100.0) == 100.0
    assert config_module._as_float("inf", 100.0) == 100.0
    assert config_module._as_float(None, 100.0) == 100.0


def test_cli_catalog_sharpness_json_and_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]

    monkeypatch.setattr(
        sharpness, "score_row",
        lambda cfg, row, **kwargs: {"score": 42.0, "backend": "ffmpeg", "used": "preview"},
    )
    monkeypatch.setattr(sharpness, "scoring_backend", lambda cfg, which=None: ("ffmpeg", "/f"))

    assert cli.main(["catalog", "sharpness", "--db", str(db), "--limit", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scored"] == 2
    assert payload["backend"] == "ffmpeg"
    assert payload["soft_threshold"] == SHARPNESS_SOFT_THRESHOLD

    assert cli.main(["catalog", "sharpness", "--db", str(db), "--limit", "1"]) == 0
    human = capsys.readouterr().out
    assert "sharpness: scored=1" in human
    assert "(looks soft)" in human
