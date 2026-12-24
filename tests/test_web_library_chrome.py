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
        'id="pane-cull"',
        'id="pane-grade"',
        'id="pane-tag"',
        'id="pane-export"',
        'id="pane-sessionize"',
        'id="pane-calendar"',
        'data-pane="cull"',
        'data-pane="calendar"',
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
        'id="cat-modal-video"',
        "/api/video",
        "videoUrlFor",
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


# --- GSD-330: the three owner fixes on top of the GSD-329 chrome -----------

def test_topbar_has_one_on_this_day_control() -> None:
    # The calendar pane icon is the only On This Day control; the old top bar
    # link and mode tabs are gone (sidebar redesign).
    assert PAGE.count(">on this day<") == 1
    assert '<a href="/today"' not in PAGE
    assert 'data-pane="calendar"' in PAGE


def test_calendar_dot_mark_is_bright_and_big_enough() -> None:
    rule = re.search(r"\.cal-dot\{([^}]*)\}", PAGE).group(1)
    assert "width:5px" in rule and "height:5px" in rule
    assert "#88c0d0" in rule  # accent blue, not the old faint #7b8698


_SHIM = r"""
function makeEl(id){
  return {id, textContent:'', innerHTML:'', value:'', checked:false, dataset:{},
    style:{}, children:[],
    classList:{_s:new Set(), add(...c){c.forEach(x=>this._s.add(x))}, remove(...c){c.forEach(x=>this._s.delete(x))},
      toggle(c,f){f?this._s.add(c):this._s.delete(c)}, contains(c){return this._s.has(c)}},
    appendChild(){}, addEventListener(){}, click(){}, focus(){}, remove(){},
    querySelectorAll(){return []}, querySelector(){return null},
    getAttribute(){return null}, setAttribute(){}, insertAdjacentHTML(){},
    scrollIntoView(){}, getBoundingClientRect(){return {top:0,left:0,width:0,height:0}},
    closest(){return null}};
}
const els={};
function getEl(id){ if(!els[id]) els[id]=makeEl(id); return els[id]; }
global.document={getElementById:getEl, createElement:(t)=>makeEl(t), querySelectorAll:()=>[],
  querySelector:()=>null, addEventListener(){}, body:makeEl('body'), documentElement:makeEl('html'), cookie:''};
global.window={addEventListener(){}, location:{search:'',href:'http://x/'},
  localStorage:{getItem(){return null},setItem(){}}, history:{replaceState(){}},
  setInterval:()=>0, clearInterval(){}, setTimeout:()=>0, clearTimeout:()=>0};
global.location=global.window.location; global.localStorage=global.window.localStorage;
global.history=global.window.history; global.navigator={userAgent:'node'};
global.fetch=()=>new Promise(()=>{});  // the page's first load never resolves
global.requestAnimationFrame=()=>0;
// Pin the clock to December 2026 so the calendar test does not depend on today.
const RealDate=Date, PIN_MS=new RealDate(2026,11,23,12,0,0).getTime();
class PinnedDate extends RealDate{
  constructor(...a){ if(a.length===0) super(PIN_MS); else super(...a); }
  static now(){ return PIN_MS; }
}
global.Date=PinnedDate;
const vm=require('vm'), fs=require('fs');
vm.runInThisContext(fs.readFileSync(process.argv[2],'utf8'),{filename:'page.js'});
const cfg=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));
vm.runInThisContext('CAT_MONTHS='+JSON.stringify(cfg.months)+';DAY_COUNTS='+JSON.stringify(cfg.days)+';');
if(cfg.sessions)vm.runInThisContext('SESSIONS='+JSON.stringify(cfg.sessions)+';');
if(cfg.expandMonth)vm.runInThisContext('expandTreeToMonth('+JSON.stringify(cfg.expandMonth)+');');
vm.runInThisContext('renderCatalogTree();renderCalendar();');
process.stdout.write(JSON.stringify({
  tree: els['catalog-tree'] ? els['catalog-tree'].innerHTML : '',
  cal: els['cal-grid'] ? els['cal-grid'].innerHTML : '',
  matches: (typeof findSessionsByName==='function') ? findSessionsByName('weaving').map(function(s){return s.name;}) : [],
}));
"""


def _render_page(
    tmp_path: Path,
    months: list,
    days: dict,
    sessions: list | None = None,
    expand_month: str | None = None,
) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    (tmp_path / "page.js").write_text(script)
    (tmp_path / "shim.js").write_text(_SHIM)
    cfg = {"months": months, "days": days}
    if sessions is not None:
        cfg["sessions"] = sessions
    if expand_month is not None:
        cfg["expandMonth"] = expand_month
    (tmp_path / "data.json").write_text(json.dumps(cfg))
    result = subprocess.run(
        [node, str(tmp_path / "shim.js"), str(tmp_path / "page.js"), str(tmp_path / "data.json")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    return {"tree": out["tree"], "cal": out["cal"], "matches": out.get("matches", [])}


def test_tree_opens_the_active_month_branch_and_calendar_draws_dots(tmp_path: Path) -> None:
    months = [
        {"month": "2099-10", "files": 3},   # future outlier, must not win
        {"month": "2021-12", "files": 40},
        {"month": "2021-09", "files": 7},
        {"month": "2020-09", "files": 5},
        {"month": "1969-12", "files": 2},
    ]
    days = {
        "12-23": {"files": 605, "first": 2003, "last": 2019},
        "12-05": {"files": 12, "first": 2005, "last": 2018},
        "09-19": {"files": 3, "first": 2020, "last": 2021},
    }
    out = _render_page(tmp_path, months, days)

    rows = re.findall(r'class="tree-row (decade|year|month)( active)?"[^>]*>.*?tlabel">([^<]*)<', out["tree"])
    # 2090s stays shut; the newest real month's decade and year are open.
    assert ("decade", "", "2090s") in rows
    assert ("decade", "", "2020s") in rows
    assert ("year", "", "2021") in rows
    months_shown = [r[2] for r in rows if r[0] == "month"]
    assert "2021-12" in months_shown
    # The active month is highlighted and the other year stays collapsed.
    assert ("month", " active", "2021-12") in rows
    assert ("year", "", "2020") in rows
    assert "2020-09" not in months_shown
    assert "1969-12" not in months_shown

    # Calendar: one dot per day that has catalog frames, none for empty days.
    cells = re.findall(r'data-md="(\d{2}-\d{2})"', out["cal"])
    assert len(cells) == 42
    dots = re.findall(r'data-md="(\d{2}-\d{2})"[^>]*><span>\d+</span><span class="cal-dot"', out["cal"])
    assert sorted(set(dots)) == ["12-05", "12-23"]


def test_tree_reveals_session_in_non_active_month_when_expanded(tmp_path: Path) -> None:
    months = [
        {"month": "2022-01", "files": 10},
        {"month": "2021-12", "files": 5},
    ]
    sessions = [
        {
            "name": "reception",
            "date": "2021-12-15",
            "path": "/archive/2021/2021-12-15-reception",
            "raw": 3,
        }
    ]
    # Default tree state: the active month is 2022-01, so the 2021 branch
    # (and the shoot in it) stays collapsed — the reported bug.
    hidden = _render_page(tmp_path, months, {}, sessions=sessions)
    assert "reception" not in hidden["tree"]

    # After expandTreeToMonth (now done on tab activation and when a reload
    # discovers new sessions), the shoot row is rendered under 2021-12.
    shown = _render_page(
        tmp_path, months, {}, sessions=sessions, expand_month="2021-12"
    )
    assert "2021-12-15 reception" in shown["tree"]


def test_session_name_search_finds_sessions_by_name(tmp_path: Path) -> None:
    months = [{"month": "2021-12", "files": 5}]
    sessions = [
        {"name": "676-fuji", "date": "2026-10-31", "path": "/a/2026-10-31-676-fuji", "raw": 1},
        {"name": "weaving-demo", "date": "2021-12-15", "path": "/a/2021-12-15-weaving-demo", "raw": 3},
    ]
    out = _render_page(tmp_path, months, {}, sessions=sessions)
    assert out["matches"] == ["weaving-demo"]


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
