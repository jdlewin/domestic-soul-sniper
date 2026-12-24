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


# --- GSD-330: the three owner fixes on top of the GSD-329 chrome -----------

def test_topbar_has_one_on_this_day_control() -> None:
    # The mode tab is the only On This Day control; the old top bar link is gone.
    assert PAGE.count(">on this day<") == 1
    assert '<a href="/today"' not in PAGE
    assert 'data-mode="onthisday"' in PAGE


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
if(cfg.pre) vm.runInThisContext(cfg.pre);
vm.runInThisContext('renderCatalogTree();renderCalendar();');
const out={
  tree: els['catalog-tree'] ? els['catalog-tree'].innerHTML : '',
  cal: els['cal-grid'] ? els['cal-grid'].innerHTML : '',
  panel: els['sessionize-panel'] ? els['sessionize-panel'].style.display : undefined,
  szdiv: els['sz-divider'] ? els['sz-divider'].style.display : undefined,
};
if(cfg.tabs){
  vm.runInThisContext('SESSIONS='+JSON.stringify(cfg.tabs.sessions)+';SESS='+JSON.stringify(cfg.tabs.active)+';MODE="proofs";renderShootTabs();');
  out.tabs=els['shoot-tabs'] ? els['shoot-tabs'].innerHTML : '';
}
process.stdout.write(JSON.stringify(out));
"""


def _render_page(
    tmp_path: Path, months: list, days: dict, pre: str | None = None, tabs: dict | None = None
) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    (tmp_path / "page.js").write_text(script)
    (tmp_path / "shim.js").write_text(_SHIM)
    data: dict = {"months": months, "days": days}
    if pre:
        data["pre"] = pre
    if tabs is not None:
        data["tabs"] = tabs
    (tmp_path / "data.json").write_text(json.dumps(data))
    result = subprocess.run(
        [node, str(tmp_path / "shim.js"), str(tmp_path / "page.js"), str(tmp_path / "data.json")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    return {
        "tree": out["tree"],
        "cal": out["cal"],
        "panel": out.get("panel"),
        "szdiv": out.get("szdiv"),
        "tabs": out.get("tabs"),
    }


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


def test_tree_follows_the_open_shoot_month_not_an_unrelated_one(tmp_path: Path) -> None:
    months = [
        {"month": "2022-01", "files": 10},
        {"month": "2020-03", "files": 4},
    ]
    days = {"01-15": {"files": 10, "first": 2022, "last": 2022}}
    # A 2020-03 shoot is open in proofs mode: the tree must not highlight 2022-01.
    pre = (
        "SESSIONS=[{path:'/s/skate',date:'2020-03-26',name:'skateboard-test',raw:4}];"
        "SESS='/s/skate';setMode=async()=>{};MODE='proofs';"
    )
    out = _render_page(tmp_path, months, days, pre=pre)
    rows = re.findall(r'class="tree-row (decade|year|month)( active)?"[^>]*>.*?tlabel">([^<]*)<', out["tree"])
    assert ("month", " active", "2020-03") in rows
    assert ("month", " active", "2022-01") not in rows


def test_tree_highlights_no_month_when_the_shoot_month_is_absent(tmp_path: Path) -> None:
    months = [{"month": "2022-01", "files": 10}]
    pre = "SESSIONS=[{path:'/s/skate',date:'2019-07-04',name:'old',raw:1}];SESS='/s/skate';MODE='proofs';"
    out = _render_page(tmp_path, months, {}, pre=pre)
    assert 'tree-row month active' not in out["tree"]
    assert 'tree-row month' in out["tree"]


def test_tree_ignores_a_stale_month_box_when_a_shoot_is_open(tmp_path: Path) -> None:
    # Proofs keeps the old library month in the month box. With a shoot open
    # whose month is not in the catalog, that stale value must not be painted.
    months = [{"month": "2022-01", "files": 10}]
    pre = (
        "document.getElementById('lib-month').value='2022-01';"
        "SESSIONS=[{path:'/s/skate',date:'2019-07-04',name:'old',raw:1}];"
        "SESS='/s/skate';MODE='proofs';"
    )
    out = _render_page(tmp_path, months, {}, pre=pre)
    assert 'tree-row month active' not in out["tree"]
    assert 'tree-row month' in out["tree"]


def test_tree_still_highlights_the_month_box_in_library(tmp_path: Path) -> None:
    months = [
        {"month": "2022-01", "files": 10},
        {"month": "2021-09", "files": 7},
    ]
    pre = "document.getElementById('lib-month').value='2021-09';MODE='library';"
    out = _render_page(tmp_path, months, {}, pre=pre)
    rows = re.findall(r'class="tree-row (decade|year|month)( active)?"[^>]*>.*?tlabel">([^<]*)<', out["tree"])
    assert ("month", " active", "2021-09") in rows
    assert ("month", " active", "2022-01") not in rows


def test_sessionize_panel_is_hidden_outside_library(tmp_path: Path) -> None:
    months = [{"month": "2021-12", "files": 40}]
    proofs = _render_page(tmp_path, months, {}, pre="MODE='proofs';updateRailChrome('proofs');")
    assert proofs["panel"] == "none" and proofs["szdiv"] == "none"
    library = _render_page(tmp_path, months, {}, pre="MODE='library';updateRailChrome('library');")
    assert library["panel"] == "" and library["szdiv"] == ""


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


# --- GSD-338: UI cleanup pass (labels, neutral status, tabs, strip, sessionize)

STRIP_JS_SHIM = r"""
function makeEl(id){
  return {id, textContent:'', innerHTML:'', value:'', checked:false, dataset:{},
    style:{}, children:[], innerHTML_set:0,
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
global.window={addEventListener(){}, location:{search:'',href:'http://x/'}};
global.location=global.window.location;
global.navigator={userAgent:'node'};
const cfg=JSON.parse(require('fs').readFileSync(process.argv[3],'utf8'));
global.fetch=()=>Promise.resolve({ok:true,json:()=>Promise.resolve(cfg.months_payload)});
const vm=require('vm'), fs=require('fs');
vm.runInThisContext(fs.readFileSync(process.argv[2],'utf8'),{filename:'strip.js'});
setTimeout(()=>{
  process.stdout.write(JSON.stringify({
    months: els['months'] ? els['months'].innerHTML : '',
    strip: els['strip'] ? els['strip'].innerHTML : '',
  }));
},60);
"""


def _run_strip_page(tmp_path: Path, months_payload: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", web.STRIP_PAGE, re.DOTALL).group(1)
    (tmp_path / "strip.js").write_text(script)
    (tmp_path / "strip_shim.js").write_text(STRIP_JS_SHIM)
    (tmp_path / "strip_data.json").write_text(json.dumps({"months_payload": months_payload}))
    result = subprocess.run(
        [node, str(tmp_path / "strip_shim.js"), str(tmp_path / "strip.js"),
         str(tmp_path / "strip_data.json")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_topbar_and_rail_buttons_carry_visible_text_labels() -> None:
    # Glyph-only buttons are gone: each top bar control says what it does.
    assert '<span class="tglyph">☰</span>shoots' in PAGE
    assert '<span class="tglyph">⌘K</span>commands' in PAGE
    assert '<span class="tglyph">▥</span>panel' in PAGE
    for label in ("proofs", "grade", "export", "library", "day"):
        assert f'<span class="rlabel">{label}</span>' in PAGE
    for glyph in ("⚑", "◐", "⇪", "✂"):
        assert f'<span class="pglyph">{glyph}</span>' in PAGE


def test_ready_status_is_neutral_grey_not_amber() -> None:
    rule = re.search(r"#job\{([^}]*)\}", PAGE).group(1)
    assert "#9aa5b5" in rule
    assert "#ebcb8b" not in rule
    # Amber is kept for an actual failure, not for the idle word "ready".
    assert "#job.warn{color:#ebcb8b}" in PAGE
    assert "classList.toggle('warn'" in PAGE


def test_shoot_tab_row_scrolls_with_a_fade_and_keeps_the_active_tab_visible(
    tmp_path: Path,
) -> None:
    rule = re.search(r"\.shoot-tab-bar\{([^}]*)\}", PAGE).group(1)
    assert "overflow-x:auto" in rule
    assert ".shoot-tab-bar.has-more" in PAGE
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    assert "scrollIntoView" in script and "activeIndex>=8" in script

    sessions = [
        {"path": f"/s/s{i}", "date": f"2026-01-{i + 1:02d}", "name": f"shoot-{i}", "raw": 1}
        for i in range(12)
    ]
    out = _render_page(
        tmp_path, [{"month": "2021-12", "files": 4}], {},
        tabs={"sessions": sessions, "active": "/s/s10"},
    )
    tabs_html = out["tabs"]
    assert 'data-path="/s/s10"' in tabs_html
    assert 'shoot-tab active' in tabs_html
    # The window slides to hold the open shoot, so its tab is never pushed off the row:
    # three tabs before it, itself, then the rest up to the eight-tab cap, plus the "+" tab.
    assert tabs_html.count('class="shoot-tab') == 6
    assert 'data-path="/s/s0"' not in tabs_html


def test_strip_page_collapses_junk_months_and_shows_the_empty_prompt(
    tmp_path: Path,
) -> None:
    months_payload = {
        "initialized": True,
        "undated": 5,
        "months": (
            [{"month": "0001-12", "files": 10038}]
            + [{"month": "2099-10", "files": 7}]
            + [{"month": f"{year}-0{month}", "files": 10}
               for year in (2021, 2020, 2019, 2018) for month in (1, 2, 3)]
        ),
    }
    out = _run_strip_page(tmp_path, months_payload)
    months_html = out["months"]
    assert months_html.count('month-btn undated') == 1
    assert "10,050" in months_html  # 10038 + 7 + 5 undated
    assert 'data-month="0001-12"' not in months_html
    assert 'data-month="2099-10"' not in months_html
    # The newest three years show as pill groups; older years sit behind a button.
    assert months_html.count('class="month-year"') >= 3
    assert ">2021</span>" in months_html and ">2019</span>" in months_html
    assert 'data-month="2018-01"' not in months_html
    assert 'id="months-more"' in months_html
    # The panel area says what to do instead of sitting empty.
    assert "pick a month, then a day" in out["strip"]


def test_strip_page_and_sessionize_page_scripts_are_valid_javascript(
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    for name, page in (("strip", web.STRIP_PAGE), ("sessionize", web.SESSIONIZE_PAGE)):
        script = re.search(r"<script>(.*)</script>", page, re.DOTALL).group(1)
        path = tmp_path / f"{name}.js"
        path.write_text(script)
        result = subprocess.run(
            [node, "--check", str(path)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_sessionize_page_matches_the_library_panel_wording_and_actions() -> None:
    page = web.SESSIONIZE_PAGE
    assert "parent folder with RAFs" not in page
    assert "folder with stills (any image type)" in page
    # Load and confirm sit in one action row, so confirm is not stranded.
    assert (
        '<span class="action-row"><button id="b-load">load folder</button>'
        '<button id="b-confirm" class="primary" disabled>confirm — create sessions</button></span>'
    ) in page
    # Help text is readable and sits above the strip instead of under its edge.
    assert "#help{font:12px ui-monospace,monospace;color:#9aa5b5" in page
    assert page.index('id="help"') < page.index('id="strip-wrap"')
    # The empty strip says how to fill it.
    assert 'id="strip-empty"' in page
    assert "load a folder to see its photos here" in page
