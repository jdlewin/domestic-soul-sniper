"""GSD-340 slice 1: look-comparison grid renderer, cache and web endpoints."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import grade, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.grade import (
    GRID_MODES,
    build_grid,
    grade_stack,
    grid_tile_specs,
)
from domestic_soul_sniper.session import SESSION_FILENAME, Session, save_session
from domestic_soul_sniper.tune import PARAMS, save_tune

STEM = "20261218_120001_X-E3_DSCF1001"


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        archive_root=str(tmp_path / "archive"),
        catalog_path=str(tmp_path / "catalog.db"),
        default_stock="acros",
        color_stock="pro-neg-hi",
        tools={"rawtherapee-cli": "/fake/rawtherapee-cli"},
    )


def _session(tmp_path: Path, *, color_stock: str | None = "pro-neg-hi") -> Session:
    root = tmp_path / "archive" / "2026" / "2026-12-18-look-grid"
    session = Session(
        name="look-grid", date="2026-12-18", path=str(root),
        stock="acros", color_stock=color_stock,
    )
    session.ensure_dirs()
    (session.raw_dir() / f"{STEM}.RAF").write_bytes(b"raw-bytes")
    (session.proof_neutral_dir() / f"{STEM}.jpg").write_bytes(b"proof")
    save_session(session)
    return session


@pytest.fixture()
def grid_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "grid-cache"
    monkeypatch.setenv("DOMESTIC_SOUL_SNIPER_GRID_CACHE", str(cache))
    return cache


@pytest.fixture()
def fake_rt(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Stand-in RawTherapee: one call per tile, JPEG-magic bytes name the stack."""
    calls: list[dict] = []

    def process(**kwargs) -> list[Path]:
        inputs = list(kwargs["inputs"])
        pp3 = [p.name for p in kwargs["pp3_files"]]
        out: Path = kwargs["output_dir"]
        out.mkdir(parents=True, exist_ok=True)
        calls.append({"inputs": inputs, "pp3": pp3, **kwargs})
        produced = []
        for raw in inputs:
            target = out / f"{raw.stem}.jpg"
            target.write_bytes(b"\xff\xd8" + f"{pp3}".encode())
            produced.append(target)
        return produced

    monkeypatch.setattr(grade.rt, "process", process)
    monkeypatch.setattr(
        grade, "_downscale_tile", lambda cfg, src, dest: dest.write_bytes(src.read_bytes())
    )
    return calls


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def test_grid_renderer_caches_tiles_and_writes_nothing_into_session(
    tmp_path: Path, grid_env: Path, fake_rt: list[dict]
) -> None:
    cfg = _cfg(tmp_path)
    s = _session(tmp_path)
    yaml_before = (s.root() / SESSION_FILENAME).read_bytes()
    graded_before = _tree(s.root() / "graded")
    stages_before = repr(s.stages)
    stock_before = (s.stock, s.color_stock)

    result = build_grid(cfg, s, STEM, "stocks")

    assert result["stem"] == STEM and result["mode"] == "stocks"
    expected = list(grade.KNOWN_STOCKS)
    assert [t["label"] for t in result["tiles"]] == expected
    assert [t["variant"] for t in result["tiles"]] == [
        "color" if stock in grade.COLOR_STOCKS else "mono" for stock in expected
    ]
    assert all(t["tune"] is None for t in result["tiles"])
    assert len(fake_rt) == len(expected)
    assert all(call["fast"] is True and call["jpeg_quality"] == 85 for call in fake_rt)
    assert all(call["inputs"][0].name == f"{STEM}.RAF" for call in fake_rt)
    # One cached file per tile, and the color stack names the tile's own stock.
    assert sorted(p.name for p in grid_env.glob("*.jpg")) == sorted(
        f"{t['token']}.jpg" for t in result["tiles"]
    )
    color_stacks = [c["pp3"] for c in fake_rt if c["pp3"][-1] == "astia.pp3"]
    assert len(color_stacks) == 1

    # Steps mode: one tile per direction per tune parameter, mono only.
    steps = build_grid(cfg, s, STEM, "steps")
    labels = [t["label"] for t in steps["tiles"]]
    assert len(steps["tiles"]) == 2 * len(PARAMS)
    assert "exposure -1 step" in labels and "exposure +1 step" in labels
    assert all(t["variant"] == "mono" for t in steps["tiles"])
    exposure_minus = next(t for t in steps["tiles"] if t["label"] == "exposure -1 step")
    assert exposure_minus["tune"]["exposure"] == -0.1
    stock_tiles = len(grade.KNOWN_STOCKS)
    assert len(fake_rt) == stock_tiles + 2 * len(PARAMS)
    assert len(list(grid_env.glob("*.jpg"))) == stock_tiles + 2 * len(PARAMS)

    # Nothing in the session moved: graded dir, session.yaml, stock, stages.
    assert _tree(s.root() / "graded") == graded_before
    assert (s.root() / SESSION_FILENAME).read_bytes() == yaml_before
    assert (s.stock, s.color_stock) == stock_before
    assert repr(s.stages) == stages_before


def test_grid_second_run_is_all_cache_hits(
    tmp_path: Path, grid_env: Path, fake_rt: list[dict]
) -> None:
    cfg = _cfg(tmp_path)
    s = _session(tmp_path)

    first = build_grid(cfg, s, STEM, "stocks")
    calls_after_first = len(fake_rt)
    second = build_grid(cfg, s, STEM, "stocks")

    stock_tiles = len(grade.KNOWN_STOCKS)
    assert len(fake_rt) == calls_after_first == stock_tiles
    assert second["tiles"] == first["tiles"]

    steps_first = build_grid(cfg, s, STEM, "steps")
    calls_after_steps = len(fake_rt)
    steps_second = build_grid(cfg, s, STEM, "steps")
    assert len(fake_rt) == calls_after_steps == stock_tiles + 2 * len(PARAMS)
    assert steps_second["tiles"] == steps_first["tiles"]

    # A changed raw (size/mtime) makes a new cache key, so it renders again.
    raw = s.raw_dir() / f"{STEM}.RAF"
    os.utime(raw, (time.time() + 30, time.time() + 30))
    build_grid(cfg, s, STEM, "stocks")
    assert len(fake_rt) == calls_after_steps + stock_tiles


def test_grid_steps_clamp_and_bad_requests_refused(
    tmp_path: Path, grid_env: Path, fake_rt: list[dict]
) -> None:
    cfg = _cfg(tmp_path)
    s = _session(tmp_path)
    # Tune pinned at the top of exposure and the bottom of contrast.
    save_tune(s.root(), {"exposure": 2.0, "contrast": 0.0})

    specs = grid_tile_specs(s, "steps")
    by_label = {t["label"]: t for t in specs}
    assert "exposure +1 step" not in by_label  # clamped to 2.0 = current look
    assert "contrast -1 step" not in by_label  # clamped to 0.0 = current look
    assert by_label["exposure -1 step"]["tune"]["exposure"] == 1.9
    assert by_label["contrast +1 step"]["tune"]["contrast"] == 1.0
    assert len(specs) == 2 * len(PARAMS) - 2
    for label, spec in by_label.items():
        for name, value in spec["tune"].items():
            _default, lo, hi, _step = PARAMS[name]
            assert lo <= value <= hi, f"{label}: {name}={value} out of range"

    # Unknown stem and unknown mode are refused, not rendered.
    with pytest.raises(FileNotFoundError):
        build_grid(cfg, s, "DSCF9999", "stocks")
    with pytest.raises(ValueError):
        grid_tile_specs(s, "bogus")
    assert fake_rt == []

    # A legacy single-stock session has no color tiles; steps stay mono.
    legacy = _session(tmp_path / "legacy", color_stock=None)
    legacy_specs = grid_tile_specs(legacy, "stocks")
    assert [t["label"] for t in legacy_specs] == [
        "acros", "acros-ye", "acros-r", "acros-g",
    ]
    assert all(t["variant"] == "mono" for t in legacy_specs)
    assert all(t["variant"] == "mono" for t in grid_tile_specs(legacy, "steps"))

    # grade_stack honors an explicit color stock for the tile.
    stack = grade_stack(legacy, "astia", variant="color")
    assert stack[-1].name == "astia.pp3"


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return json.loads(urllib.request.urlopen(request).read())


def test_web_grade_grid_job_and_tile_endpoint(
    tmp_path: Path, grid_env: Path, fake_rt: list[dict]
) -> None:
    cfg = _cfg(tmp_path)
    s = _session(tmp_path)
    srv, base = _serve(cfg)
    try:
        started = _post_json(
            f"{base}/api/grade-grid",
            {"path": str(s.root()), "stem": STEM, "mode": "stocks"},
        )
        assert started["ok"] is True
        job_key = started["job"]

        job: dict = {}
        for _ in range(400):
            job = json.loads(
                urllib.request.urlopen(
                    f"{base}/api/job?" + urllib.parse.urlencode({"path": job_key})
                ).read()
            )
            if job.get("state") in ("done", "error"):
                break
            time.sleep(0.05)
        assert job["state"] == "done", job
        assert job["op"] == "grade-grid"
        assert len(job["tiles"]) == len(grade.KNOWN_STOCKS)
        assert set(job["tiles"][0]) >= {"label", "token", "stock", "variant", "tune"}

        token = job["tiles"][0]["token"]
        resp = urllib.request.urlopen(f"{base}/api/grid-tile?token={token}")
        body = resp.read()
        assert resp.headers["Content-Type"] == "image/jpeg"
        assert "immutable" in resp.headers["Cache-Control"]
        assert body.startswith(b"\xff\xd8")
        assert body == (grid_env / f"{token}.jpg").read_bytes()

        for bad in ("nope", "0" * 64, ""):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                urllib.request.urlopen(
                    f"{base}/api/grid-tile?" + urllib.parse.urlencode({"token": bad})
                )
            assert excinfo.value.code == 404

        for payload in (
            {"path": str(s.root()), "stem": "DSCF9999", "mode": "stocks"},
            {"path": str(s.root()), "stem": STEM, "mode": "bogus"},
            {"path": str(s.root()), "stem": "", "mode": "stocks"},
        ):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                _post_json(f"{base}/api/grade-grid", payload)
            assert excinfo.value.code == 400
        assert len(GRID_MODES) == 2
    finally:
        srv.shutdown()
