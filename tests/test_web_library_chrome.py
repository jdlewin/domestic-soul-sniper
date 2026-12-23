"""GSD-329: library chrome, calendar/sessionize rail and command palette.

Covers the new backend count call (one fetch feeds calendar dots and the On
This Day summary), the served mono font route, and the static shape of the
library chrome / palette in ``PAGE`` (ids, shortcuts, endpoints and a node
syntax check when node is installed).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import web
from domestic_soul_sniper.catalog import (
    catalog_day_counts,
    catalog_source_roots,
    init_catalog,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.web import PAGE

ROOT = Path(__file__).resolve().parents[1]
MONO_FONT = ROOT / "design" / "elyx" / "fonts" / "JetBrainsMonoNerdFont-Regular.ttf"
SOURCE = "Family Photos"
FIXTURE_PATHS = (
    "2021/2021-09/2021-09-19T12-00-00_a.jpg",
    "2021/2021-09/2021-09-19T12-05-00_b.RAF",
    "2021/2021-09/2021-09-20T09-00-00_c.jpg",
    "2020/2020-09/2020-09-19T08-00-00_d.heic",
    "2020/2020-01/2020-01-05T08-00-00_e.png",
)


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


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def test_day_counts_group_resolved_dates_in_one_query(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    payload = catalog_day_counts(fixture["db"])
    assert payload["initialized"] is True
    assert payload["days"]["09-19"] == {"files": 3, "first": 2020, "last": 2021}
    assert payload["days"]["09-20"] == {"files": 1, "first": 2021, "last": 2021}
    assert payload["days"]["01-05"] == {"files": 1, "first": 2020, "last": 2020}
    assert payload["earliest_year"] == 2020 and payload["latest_year"] == 2021
    # The plan called for a plain day -> counts map; top-level keys match.
    assert payload["09-19"] == payload["days"]["09-19"]
    assert catalog_day_counts(fixture["db"], source="nope")["days"] == {}

    missing = catalog_day_counts(tmp_path / "missing.db")
    assert missing["initialized"] is False and missing["days"] == {}


def test_source_roots_come_from_scan_records(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    roots = catalog_source_roots(fixture["db"])
    assert roots[SOURCE] == str(fixture["root"].resolve())


def test_http_day_counts_and_library_roots(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    srv, base = _serve(fixture["cfg"])
    try:
        payload = json.loads(urllib.request.urlopen(f"{base}/api/day-counts").read())
        assert payload["days"]["09-19"]["files"] == 3
        assert payload["09-19"]["first"] == 2020
        assert payload["earliest_year"] == 2020
        lib = json.loads(urllib.request.urlopen(f"{base}/api/library").read())
        assert lib["roots"][SOURCE] == str(fixture["root"].resolve())
    finally:
        srv.shutdown()
        srv.server_close()


def test_library_chrome_and_palette_are_present() -> None:
    for needle in (
        'id="ribbon-rail"',
        'id="catalog-search"',
        'id="catalog-tree"',
        'id="shoot-tabs"',
        'id="right-rail"',
        'id="calendar-card"',
        'id="cal-prev"',
        'id="cal-next"',
        'id="cal-today"',
        'id="otd-caption"',
        'id="sessionize-panel"',
        'id="sz-mode-copied"',
        'id="sz-mode-referenced"',
        'id="b-split-before"',
        'id="b-split-after"',
        'id="b-remove-marker"',
        'id="sz-ranges"',
        'id="sz-confirm"',
        'id="lib-hide-session"',
        'id="palette"',
        'id="palette-input"',
        'id="palette-list"',
        'id="palette-preview"',
        "↑↓ navigate · ⏎ run · esc close",
        "Sessionize visible frames…",
        "Sessionize folder…",
        "Hide in-session frames",
        "Delete rejected frames…",
        "/api/day-counts",
        "/api/sessionize",
        "/api/library",
        "⌘K",
        "Ctrl-K",
    ):
        assert needle in PAGE, needle
    assert "On This Day" in PAGE
    # Palette actions reuse the existing button/endpoint paths, not copies.
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    assert "b-delete-rejected" in script and ".click()" in script
    assert "addEventListener('keydown'" in script
    assert "handlePaletteKey" in script


def test_page_scripts_are_valid_javascript(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    path = tmp_path / "page.js"
    path.write_text(script)
    result = subprocess.run(
        [node, "--check", str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_mono_font_route_serves_jetbrains_and_404s_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _fixture(tmp_path)
    srv, base = _serve(fixture["cfg"])
    try:
        with urllib.request.urlopen(f"{base}/font/JetBrainsMonoNerdFont-Regular.ttf") as resp:
            body = resp.read()
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "font/ttf"
        assert body == MONO_FONT.read_bytes()
        assert "JetBrainsMonoNerdFont-Regular.ttf" in PAGE
        monkeypatch.setattr(web, "FONT_MONO_FILE", Path("/nonexistent/mono.ttf"))
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/font/JetBrainsMonoNerdFont-Regular.ttf")
        assert excinfo.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
