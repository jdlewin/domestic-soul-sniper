"""GSD-340 slice 1: look-comparison grid backend.

Fake RawTherapee (writes a JPEG per call) + fake tile shrinker, cache dir via
env override. Covers: tiles render once and hit cache on re-run, browsing the
grid writes nothing into the session, tune steps clamp at their bounds, and
the tile route serves only cached hex tokens.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import grade
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import load_session, save_session


@pytest.fixture()
def grid_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "grid-cache"
    monkeypatch.setenv("DOMESTIC_SOUL_SNIPER_GRID_CACHE", str(cache))
    return cache


@pytest.fixture()
def session(tmp_path: Path):
    from domestic_soul_sniper.session import Session

    root = tmp_path / "archive" / "2026" / "2026-01-02-grid"
    sess = Session(name="grid", date="2026-01-02", path=str(root), stock="acros")
    sess.ensure_dirs()
    raw = sess.raw_dir() / "20260102_100000_X-E3_DSCF9001.RAF"
    raw.write_bytes(b"II*\x00" + b"fake raf" * 40)
    save_session(sess)
    return sess


@pytest.fixture()
def fake_rt(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def _process(**kwargs):
        calls.append(len(kwargs.get("inputs") or []))
        out_dir = kwargs["output_dir"]
        out_dir.mkdir(parents=True, exist_ok=True)
        for src in kwargs["inputs"]:
            (out_dir / f"{src.stem}.jpg").write_bytes(b"\xff\xd8rt\xff\xd9")
        return [out_dir / f"{src.stem}.jpg" for src in kwargs["inputs"]]

    monkeypatch.setattr(grade.rt, "process", _process)
    monkeypatch.setattr(
        grade,
        "_shrink_to_tile",
        lambda cfg, src, dest: dest.write_bytes(b"\xff\xd8tile\xff\xd9"),
    )
    return calls


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        catalog_path=str(tmp_path / "catalog.db"),
        archive_root=str(tmp_path / "archive"),
        nas_host="",
        tools={},
    )


def test_tiles_render_once_then_hit_cache(tmp_path: Path, grid_cache, session, fake_rt) -> None:
    cfg = _cfg(tmp_path)

    first = grade.render_grid_tiles(cfg, session, "DSCF9001", "stocks")
    assert len(first) == len(grade.KNOWN_STOCKS)
    assert len(fake_rt) == len(grade.KNOWN_STOCKS)
    tokens = {t["token"] for t in first}
    assert all((grid_cache / f"{tok}.jpg").is_file() for tok in tokens)

    fake_rt.clear()
    second = grade.render_grid_tiles(cfg, session, "DSCF9001", "stocks")
    assert fake_rt == [], "cached tiles must not re-render"
    assert [t["token"] for t in second] == [t["token"] for t in first]


def test_grid_never_touches_session_state(
    tmp_path: Path, grid_cache, session, fake_rt
) -> None:
    cfg = _cfg(tmp_path)
    before = Path(session.path, "session.yaml").read_text()

    grade.render_grid_tiles(cfg, session, "DSCF9001", "steps")
    grade.render_grid_tiles(cfg, session, "DSCF9001", "stocks")

    assert Path(session.path, "session.yaml").read_text() == before
    assert not list(session.graded_variant_dir("mono").iterdir())
    assert not (Path(session.path) / "tune.yaml").exists()
    assert not (Path(session.path) / "tune.pp3").exists()


def test_step_tiles_clamp_at_bounds(tmp_path: Path, grid_cache, session) -> None:
    from domestic_soul_sniper.tune import save_tune

    # exposure pinned at its min: no downward tile, upward tile present.
    params = {"exposure": -2.0}
    save_tune(Path(session.path), params)

    specs = grade.grid_tile_specs(session, "steps")
    labels = [s["label"] for s in specs]
    assert "current" in labels
    assert any(lbl.startswith("exposure +") for lbl in labels)
    assert not any(lbl.startswith("exposure −") for lbl in labels)


def test_non_raw_frame_refused(tmp_path: Path, grid_cache, session) -> None:
    cfg = _cfg(tmp_path)
    jpg = session.raw_dir() / "20260102_100000_X-E3_DSCF9002.JPG"
    jpg.write_bytes(b"\xff\xd8tiny")
    with pytest.raises(ValueError, match="RAW"):
        grade.render_grid_tiles(cfg, session, "DSCF9002", "stocks")


def test_apply_tile_writes_only_graded_file(
    tmp_path: Path, grid_cache, session, fake_rt
) -> None:
    cfg = _cfg(tmp_path)
    before = load_session(session.path)
    names = grade.apply_look_tile(cfg, session, "DSCF9001", "acros-ye", None)

    assert names == ["20260102_100000_X-E3_DSCF9001.jpg"]
    assert (session.graded_variant_dir("mono") / names[0]).is_file()
    after = load_session(session.path)
    assert after.stock == before.stock  # apply does not change the default


def test_set_look_default_persists_stock_and_tune(
    tmp_path: Path, grid_cache, session
) -> None:
    cfg = _cfg(tmp_path)
    changed = grade.set_look_default(session, "acros-r", {"exposure": 0.5})
    assert changed["stock"] == "acros-r"

    reloaded = load_session(session.path)
    assert reloaded.stock == "acros-r"
    from domestic_soul_sniper.tune import load_tune

    assert load_tune(Path(reloaded.path))["exposure"] == 0.5


def test_http_grid_routes(tmp_path: Path, grid_cache, session, fake_rt) -> None:
    from domestic_soul_sniper import web

    cfg = _cfg(tmp_path)
    cfg.archive_root = str(tmp_path / "archive")
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/grid-tile?token=nope")
        assert excinfo.value.code == 400

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/grid-tile?token={'0' * 64}")
        assert excinfo.value.code == 404

        tiles = grade.render_grid_tiles(cfg, session, "DSCF9001", "stocks")
        resp = urllib.request.urlopen(
            f"{base}/api/grid-tile?token={tiles[0]['token']}"
        )
        assert resp.headers["Content-Type"] == "image/jpeg"
        assert resp.read().startswith(b"\xff\xd8")

        # Full job flow over HTTP.
        body = json.dumps(
            {"path": str(session.path), "op": "grade-grid",
             "stem": "DSCF9001", "mode": "stocks"}
        ).encode()
        started = json.loads(
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/run", data=body,
                    headers={"Content-Type": "application/json"}, method="POST",
                )
            ).read()
        )
        for _ in range(100):
            job = json.loads(
                urllib.request.urlopen(
                    f"{base}/api/job?path="
                    + urllib.parse.quote(started["job"], safe="")
                ).read()
            )
            if job.get("state") in ("done", "error"):
                break
            threading.Event().wait(0.1)
        assert job["state"] == "done", job
        assert len(job["tiles"]) == len(grade.KNOWN_STOCKS)
        assert job["tiles"][0]["token"]
        # Grid jobs live in their own slot: the session's own job record is untouched.
        plain = json.loads(
            urllib.request.urlopen(
                f"{base}/api/job?path=" + urllib.parse.quote(str(session.path), safe="")
            ).read()
        )
        assert plain["state"] == "idle", plain
    finally:
        srv.shutdown()
        srv.server_close()
