"""Local web UI: visual cull + pipeline actions. Stdlib core; timezonefinder
(optional) infers UTC offsets from GPS when EXIF carries none.

Grid cull (P pick / X reject / U unflag, Enter fullscreen), plus
Grade / Meta / Export buttons that run the CLI pipeline in a
background thread with polled progress. Same on-disk semantics as
the `photo` verbs (selects/, rejects/, session.yaml).
"""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .catalog import (
    CatalogSchemaError,
    catalog_library,
    catalog_months_by_date,
    init_catalog,
    neighbor_strip,
    set_cull_mark,
)
from .config import UserConfig
from .home import (
    build_on_this_day_home,
    default_month_day,
    resolve_preview_file,
)
from .purge import (
    PURGE_CONFIRM,
    purge_plan,
    purge_rejected_masters,
    rejected_manifest,
)
from .session import (
    OUTPUT_KINDS,
    SESSION_FILENAME,
    VARIANT_MONO,
    Session,
    frame_stem as _frame_stem,
    list_jpegs,
    load_session,
    save_session,
)
from .session import make_session_dir
from .status import build_status
from .tune import PARAMS, load_tune, save_tune

# GSD-328: Oswald Medium (SIL OFL, design/elyx/fonts/Oswald-Medium.ttf) is the
# filmstrip edge-print font. Missing file -> 404 and the CSS font stack falls
# back to Arial Narrow / system sans.
FONT_ROUTE = "/font/Oswald-Medium.ttf"
FONT_FILE = Path(__file__).resolve().parents[2] / "design" / "elyx" / "fonts" / "Oswald-Medium.ttf"

# view name -> session subdir accessor
def _view_dir(session: Session, view: str, variant: str | None = None) -> Path:
    """Folder shown for one UI view. graded/print/web follow the variant."""
    if view in OUTPUT_KINDS:
        dirs = session.variant_dirs(view)
        picked = dirs.get(variant or VARIANT_MONO)
        if picked is not None:
            return picked
        return dirs.get(VARIANT_MONO) or session.root() / OUTPUT_KINDS[view]
    return session.proof_neutral_dir()

# job store: session path -> {state, op, log, error, updated}
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_geocode_lock = threading.Lock()
_geocode_cache: dict[str, list[dict[str, str | float]]] = {}
_geocode_last_request = 0.0


def _report_job_progress(path: str, done: int, total: int, message: str) -> None:
    with _jobs_lock:
        job = _jobs.get(path)
        if not job or job.get("state") != "running":
            return
        job.update(progress=done, total=total, log=message, updated=time.time())

PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>photo cull</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin=""/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
/* Oswald Medium, SIL Open Font License 1.1 — design/elyx/fonts/Oswald-Medium.ttf (edge-print text only) */
@font-face{font-family:Oswald;src:url(/font/Oswald-Medium.ttf) format("truetype");font-weight:500;font-style:normal;font-display:swap}
:root{--ds-colors-strip-bg:#080808;--ds-colors-card-bg:#000000;--ds-colors-thumb-bg:#151515;--ds-colors-thumb-empty:#1a1a1a;--ds-colors-text:#eeeeee;--ds-colors-text-secondary:#dddddd;--ds-colors-text-dim:#888888;--ds-colors-border:#2a2a2a;--ds-colors-keep-border:#3f6a3f;--ds-colors-keep-bg:#1b3a1b;--ds-colors-keep-text:#b7e4b7;--ds-colors-reject-border:#5a2a2a;--ds-colors-reject-bg:#3a1b1b;--ds-colors-reject-text:#e4b7b7;--ds-colors-state-session-bg:#1d2f44;--ds-colors-state-session-text:#a8c8ee;--ds-colors-state-needs-bg:#402d12;--ds-colors-state-needs-text:#ffd479;--ds-colors-state-backlog-bg:#2a2a2a;--ds-colors-state-backlog-text:#cccccc}
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0}
#layout{display:flex;min-height:100vh}
#sidebar{width:250px;flex:0 0 250px;background:#151515;border-right:1px solid #333;transition:width .18s,flex-basis .18s;overflow:hidden}
#sidebar.collapsed{width:0;flex-basis:0;border:0}
#sidebar-inner{width:250px;padding:12px;box-sizing:border-box}
#sidebar-inner input{max-width:100%;box-sizing:border-box}
#shoot-list{display:flex;flex-direction:column;gap:4px;margin:12px 0}
.shoot-option{width:100%;text-align:left;white-space:normal}
.shoot-option.active{border-color:#9ccc9c;background:#1b3a1b;color:#d7f2d7}
#main{min-width:0;flex:1}
#controls{position:sticky;top:0;z-index:5}
header{padding:10px 16px;background:#1a1a1a;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
#topbar{justify-content:space-between;border-bottom:1px solid #333}
#task-progress{display:grid;grid-template-columns:minmax(140px,1fr) 150px 42px;gap:8px;align-items:center;width:min(560px,54vw);font-size:12px;color:#ddd}
#job{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#ffcc80}
#progress-track{height:7px;border-radius:5px;background:#303030;overflow:hidden}
#progress-fill{display:block;width:0;height:100%;background:#85bd85;transition:width .2s}
#progress-track.indeterminate #progress-fill{width:35%;animation:progress-slide 1.2s ease-in-out infinite alternate}
#progress-percent{color:#aaa;text-align:right;font:11px ui-monospace,monospace}
@keyframes progress-slide{from{transform:translateX(0)}to{transform:translateX(185px)}}
#mode-nav{display:flex;gap:6px}
.mode-tab.active{background:#365336;border-color:#79a879;color:#efffef}
.mode-controls{display:none}
.mode-controls.active{display:flex}
.mode-panel{padding:12px 16px;background:#141414;border-bottom:1px solid #252525;gap:12px;align-items:center;flex-wrap:wrap}
select,button{background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 10px;font-size:14px}
button{cursor:pointer}button:hover{background:#333}
button.danger{color:#ef9a9a;border-color:#8b3030}
button.primary{color:#b9e4b9;border-color:#4f8b4f;background:#183018;font-weight:700}
#bar{font-size:13px;color:#aaa}
#help{font-size:12px;color:#777}
#grid{display:flex;flex-direction:column;gap:0;padding:12px;background:#080808}
.sheet-row{display:grid;gap:10px;padding:0 10px 12px;background:#000;border-top:1px solid #2a2a2a}
.map-overlay{position:absolute;top:8px;z-index:400;background:#1a1a1a;border:1px solid #444;border-radius:6px;padding:8px 10px;font-size:13px;display:flex;gap:8px;flex-direction:column;max-width:min(440px,70vw)}
#map-search{left:8px}
#map-tools{right:8px;flex-direction:row;align-items:center;flex-wrap:wrap;max-width:90vw}
#map-search-form{display:flex;gap:6px;align-items:center}
#map-address{width:min(280px,48vw)}
#map-search-status,.map-attribution{font-size:11px;color:#aaa}
#map-search-results{display:flex;flex-direction:column;gap:4px;max-height:170px;overflow:auto}
#map-search-results:empty{display:none}
.map-result{width:100%;text-align:left;white-space:normal}
.row-note{grid-column:1/-1;display:flex;justify-content:space-evenly;gap:24px;background:#000;border-bottom:1px solid #1c1c1c;color:#ddd;font:600 10px/1.3 ui-monospace,monospace;letter-spacing:.22em;text-transform:uppercase;padding:8px 2px 10px}
.edge-cell{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden}
.edge-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.edge-arrow{flex:0 0 auto;color:#fff;font-size:14px;letter-spacing:0}
.fig{position:relative;cursor:pointer;border:2px solid transparent;overflow:hidden;background:#000}
.frame-head{height:24px;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:0 4px;color:#eee;font:600 11px/1.1 ui-monospace,monospace;letter-spacing:.09em;text-transform:uppercase}
.frame-stock{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.frame-time{white-space:nowrap}
.frame-no{white-space:nowrap;font-size:12px;letter-spacing:.12em}
.fig img{width:100%;height:var(--thumb-height,220px);object-fit:cover;display:block}
#thumb-size-control{display:flex;align-items:center;gap:7px;color:#bbb;font-size:12px;white-space:nowrap}
#thumb-size{width:130px;accent-color:#9ccc9c;padding:0;border:0;background:transparent}
#thumb-size-value{min-width:42px;color:#eee;font:600 11px ui-monospace,monospace;text-align:right}
.fig.focus{border-color:#ddd}
.fig.kept{border-color:#d8d0a0}
.fig.kept.focus{border-color:#fff1a8}
.fig.rejected{border-color:#777;opacity:.55}
.fig.rejected.focus{border-color:#ddd}
.fig.grade-selected{outline:3px solid #42a5f5;outline-offset:-3px}
.pick-toggle{position:absolute;top:30px;left:8px;z-index:2;margin:0;padding:2px 4px;border:0;border-radius:0;background:rgba(0,0,0,.72);color:#fff;font:600 14px/1.1 ui-monospace,monospace;letter-spacing:.04em;cursor:pointer}
.pick-toggle:hover{background:rgba(0,0,0,.9)}
#light{position:fixed;inset:0;background:rgba(0,0,0,.95);display:none;z-index:20;flex-direction:column;align-items:center;justify-content:center}
#light.open{display:flex}
#light img{max-width:96vw;max-height:88vh;object-fit:contain;border:3px solid #333;border-radius:8px}
#light.kept img{border-color:#4caf50}
#light.rejected img{border-color:#c62828}
#lightcap{margin-top:8px;font-size:14px;color:#ccc}
#lightmeta{display:none}
header.sub{background:#141414;font-size:12px}
.pill{display:inline-block;padding:2px 8px;border-radius:10px;margin-right:6px;background:#222;color:#888;border:1px solid #333}
.pill.on{background:#1b3a1b;color:#9ccc9c;border-color:#2e7d32}
#meta-cur{font-size:12px;color:#888}
button:disabled{opacity:.4;cursor:wait}
input{background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 10px;font-size:14px}
#tune{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.tctl{display:flex;gap:6px;align-items:center;font-size:12px;color:#bbb}
.tctl input[type=range]{width:110px;accent-color:#9ccc9c;padding:0;border:none;background:transparent}
.tctl b{color:#eee;min-width:42px;text-align:right;font-weight:600}
@media(max-width:700px){#sidebar{position:fixed;top:0;bottom:0;z-index:15;box-shadow:8px 0 20px #0008}#sidebar.collapsed{box-shadow:none}#tune{width:100%}.tctl{flex:1 1 130px}}
#cat-panel{background:#080808}
#cat-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:12px 16px;background:#141414;border-bottom:1px solid #252525}
#cat-bar input,#cat-bar select{font-size:13px}
#cat-title{color:#9ccc9c;font:600 12px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase}
#cat-counts{padding:8px 16px;color:#bbb;font:12px ui-monospace,monospace;background:#0f0f0f;border-bottom:1px solid #1c1c1c}
.cgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;padding:12px 16px}
.ccard{background:#000;border:1px solid #2a2a2a;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;cursor:pointer}
.ccard.keep{border-color:#3f6a3f;box-shadow:0 0 0 1px #2e7d32 inset}
.ccard.reject{border-color:#5a2a2a;opacity:.55}
.ccard img.cthumb{width:100%;height:150px;object-fit:cover;display:block;background:#0a0a0a}
.cbadges{display:flex;justify-content:space-between;gap:6px;padding:6px 8px 0;font:600 10px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}
.cstate{padding:1px 5px;border-radius:4px;background:#222;color:#ddd}
.cstate.keep{background:#1b3a1b;color:#b7e4b7}
.cstate.reject{background:#3a1b1b;color:#e4b7b7}
.cname{padding:6px 8px 0;font:12px ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.csub{padding:2px 8px;color:#888;font-size:11px}
.cacts{display:flex;gap:6px;padding:8px}
.cacts button{padding:2px 8px;font-size:11px}
.year-group h2{font:600 13px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase;color:#ddd;padding:12px 16px 0;margin:0}
.year-group h2 .count{color:#888;font-weight:400;letter-spacing:0}
.cnote{padding:8px 16px;color:#888;font-size:12px}
#cat-modal{position:fixed;inset:0;background:rgba(0,0,0,.9);display:none;align-items:center;justify-content:center;z-index:60;padding:20px}
#cat-modal.open{display:flex}
#cat-modal .cm-box{background:#141414;border:1px solid #333;border-radius:8px;max-width:min(1100px,96vw);max-height:94vh;overflow:auto}
#cat-modal img{display:block;max-width:100%;max-height:72vh;margin:0 auto;background:#000}
#cat-modal .cm-meta{padding:10px 12px;font:12px ui-monospace,monospace;color:#bbb;line-height:1.5}
/* GSD-328 filmstrip rows: design/elyx/screens/library.elyx + cull-proofs.elyx */
.film-list{display:flex;flex-direction:column;align-items:flex-start;gap:16px;padding:12px 16px}
#grid.film-mode{gap:16px;padding:12px 16px;align-items:flex-start}
.filmstrip{display:flex;flex-direction:column;gap:8px;width:860px;max-width:100%;box-sizing:border-box;background:var(--ds-colors-strip-bg,#080808);border-radius:4px;padding:10px 12px}
.film-top{display:flex;justify-content:space-between;align-items:center;width:100%}
.film-print{width:450px;max-width:100%;height:16px;overflow:hidden;white-space:nowrap;text-align:center;color:var(--ds-colors-text-secondary,#ddd);font-family:Oswald,"Arial Narrow",system-ui,sans-serif;font-weight:500;font-size:11px;letter-spacing:.46em;line-height:16px}
.film-roll{white-space:nowrap;color:var(--ds-colors-text-dim,#888);font-family:Oswald,"Arial Narrow",system-ui,sans-serif;font-weight:500;font-size:10px;letter-spacing:.18em}
.film-frames{display:flex;gap:12px;align-items:flex-start;width:100%}
.film-bottom{display:flex;gap:12px;width:100%}
.film-cell{display:flex;justify-content:space-between;align-items:center;width:200px;flex:0 0 200px;box-sizing:border-box;min-width:0;padding:3px 2px}
.film-cell .edge-no{width:44px;flex:0 0 44px;color:var(--ds-colors-text,#eee);font-size:11px;letter-spacing:.1em;line-height:1.2;white-space:nowrap}
.film-cell .edge-time{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:center;color:var(--ds-colors-text-dim,#888);font-family:"JetBrainsMono NF",ui-monospace,monospace;font-size:11px;line-height:1.2}
.film-cell .edge-arrow{width:44px;flex:0 0 44px;text-align:right;color:var(--ds-colors-text,#eee);font-size:11px;letter-spacing:.1em;line-height:1.2}
.fcard,.film-card{position:relative;width:200px;flex:0 0 200px;box-sizing:border-box;display:flex;flex-direction:column;background:var(--ds-colors-card-bg,#000);border:1px solid var(--ds-colors-border,#2a2a2a);border-radius:3px;overflow:hidden;cursor:pointer}
.fcard.keep,.film-card.keep{border-color:var(--ds-colors-keep-border,#3f6a3f)}
.fcard.reject,.film-card.reject{border-color:var(--ds-colors-reject-border,#5a2a2a);opacity:.55}
.fthumb{position:relative;width:100%;height:150px;flex:0 0 150px;overflow:hidden;display:flex;align-items:center;justify-content:center;background:var(--ds-colors-thumb-bg,#151515)}
.fthumb.empty{background:var(--ds-colors-thumb-empty,#1a1a1a)}
.fthumb .fempty{color:var(--ds-colors-text-dim,#888);font-size:11px}
.fthumb img{width:100%;height:150px;object-fit:cover;display:block;background:var(--ds-colors-thumb-bg,#151515)}
.fbadge{position:absolute;left:8px;top:8px;padding:2px 6px;border-radius:4px;background:var(--ds-colors-state-backlog-bg,#2a2a2a);color:var(--ds-colors-state-backlog-text,#ccc);font-size:10px;line-height:1.2;white-space:nowrap}
.fbadge.keep{background:var(--ds-colors-keep-bg,#1b3a1b);color:var(--ds-colors-keep-text,#b7e4b7)}
.fbadge.reject{background:var(--ds-colors-reject-bg,#3a1b1b);color:var(--ds-colors-reject-text,#e4b7b7)}
.fbadge.session{background:var(--ds-colors-state-session-bg,#1d2f44);color:var(--ds-colors-state-session-text,#a8c8ee)}
.fbadge.needs{background:var(--ds-colors-state-needs-bg,#402d12);color:var(--ds-colors-state-needs-text,#ffd479)}
.fcard .cacts{position:absolute;left:0;right:0;bottom:0;display:flex;gap:4px;padding:4px 6px;background:rgba(0,0,0,.78);opacity:0;transition:opacity .12s;pointer-events:none}
.fcard:hover .cacts,.fcard:focus-within .cacts{opacity:1;pointer-events:auto}
.fcard .cacts button{padding:1px 6px;font-size:10px;border-radius:4px}
.film-card .pick-toggle{top:auto;bottom:6px;left:6px;opacity:0;transition:opacity .12s}
.film-card:hover .pick-toggle,.film-card.focus .pick-toggle,.film-card.grade-selected .pick-toggle{opacity:1}
</style></head><body>
<div id="layout">
<aside id="sidebar">
<div id="sidebar-inner">
<strong>shoots</strong>
<div id="shoot-list"></div>
<button id="b-import-toggle" title="copy a card into today's automatic inbox">⇪ import card</button>
<div id="import-panel" style="display:none;background:#141414;border-bottom:1px solid #222;padding:12px 0;font-size:13px">
<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
<input id="imp-source" size="36" placeholder="detecting card…" title="source folder with RAFs">
<button id="b-do-import">import card</button>
<button id="b-import-advanced" title="optional clock correction, GPS, or custom inbox name">advanced</button>
<span id="imp-status" style="color:#888"></span>
</div>
<div id="imp-advanced" style="display:none;margin-top:10px;gap:10px;flex-wrap:wrap;align-items:center">
<input id="imp-correct" size="22" placeholder="correct 1st datetime YYYY-MM-DD HH:MM" title="optional correction for FIRST frame — delta applied to all">
<input id="imp-gps" size="26" placeholder="GPS LAT,LON or Maps link (optional)" title="stored on the inbox session for later tagging">
<input id="imp-name" size="18" placeholder="card-inbox" title="optional session name; date is today">
</div>
<div style="margin-top:8px"><span id="imp-job" style="color:#ffcc80"></span></div>
</div>
</div>
</aside>
<main id="main">
<div id="controls">
<header id="topbar">
<button id="b-sidebar-toggle" aria-label="collapse shoots sidebar">☰ shoots</button>
<a href="/today" title="On This Day: everything captured on today's month-day across years" style="color:#9ccc9c;font-size:13px">on this day</a>
<a href="/strip" title="neighbor-day date triangulation strip" style="color:#9ccc9c;font-size:13px">date strip</a>
<a href="/sessionize" title="split a folder into named sessions" style="color:#9ccc9c;font-size:13px">sessionize</a>
<nav id="mode-nav" aria-label="workflow mode">
<button class="mode-tab active" data-mode="proofs">proofs</button>
<button class="mode-tab" data-mode="grading">grading</button>
<button class="mode-tab" data-mode="export">export</button>
<button class="mode-tab" data-mode="library" title="browse and cull the whole scanned catalog">library</button>
<button class="mode-tab" data-mode="onthisday" title="everything captured on one month-day across years">on this day</button>
</nav>
<div id="task-progress" aria-live="polite">
<span id="job">ready</span>
<div id="progress-track"><span id="progress-fill"></span></div>
<span id="progress-percent"></span>
</div>
</header>
<header id="proof-controls" class="mode-panel mode-controls active">
<select id="filter" title="show which frames">
<option value="all">everything</option>
<option value="kept">picks only</option>
<option value="not-rejected">picks + unselected</option>
<option value="unflagged">unflagged only</option>
</select>
<label id="thumb-size-control" for="thumb-size" title="adjust preview size (Ctrl + / Ctrl −)">frame size
<input type="range" id="thumb-size" min="160" max="900" step="10" value="240" aria-label="proof preview size">
<output id="thumb-size-value" for="thumb-size">240 px</output>
</label>
<button id="b-cull" title="unflagged only, huge previews, fullscreen first undecided">cull</button>
<button id="none">clear flags</button>
<button id="b-delete-rejected" class="danger" title="permanently delete rejected RAFs and derived JPEGs after confirmation">delete rejected…</button>
<input id="gps" placeholder="GPS coordinates (LAT,LON)" size="26" title="apply GPS only to images selected with [x]">
<input id="shift" placeholder="+2h / -90m" size="10" title="shift capture dates (camera clock fix)">
<input id="kw" placeholder="keywords, comma separated" size="22">
<button id="b-meta" title="apply keywords and time shift; GPS is limited to [x] images">tag</button>
<button id="b-clear-tags" title="remove keyword tags from this session's JPEGs">clear tags</button>
<button id="b-map-toggle" title="pick location on a map">map</button>
<span id="meta-cur"></span>
</header>
<header id="grading-controls" class="mode-panel mode-controls">
<label>film stock <select id="stock" title="film stock for grade + preview">
<option value="acros">acros</option><option value="acros-ye">acros-ye</option>
<option value="acros-r">acros-r</option><option value="acros-g">acros-g</option>
<option value="astia">astia</option><option value="pro-neg-hi">pro-neg-hi</option>
</select></label>
<span style="color:#9ccc9c">grade tune:</span>
<span id="tune"></span>
<button id="b-preview" title="render all non-rejected frames with current settings">refresh previews</button>
<button id="b-grade" title="develop all picked and unselected frames, excluding rejects">grade all</button>
<button id="b-tune-reset" title="reset tune to defaults">reset</button>
<span id="grade-selection" style="color:#90caf9"></span>
<span style="font-size:11px;color:#888">[ ] or Shift-click selects; no selection means all non-rejected frames</span>
<button id="b-select-visible" title="select every visible frame for a partial grade">select visible</button>
<button id="b-grade-clear" title="clear the comparison selection">clear selection</button>
<button id="b-create-shoot" class="primary" title="create a separate shoot from selected photos">create shoot from selected</button>
</header>
<header id="export-controls" class="mode-panel mode-controls">
<label>preview <select id="export-view"><option value="print">print</option><option value="web">web</option></select></label>
<label style="font-size:13px;color:#aaa;cursor:pointer"><input type="checkbox" id="strip-meta" checked style="vertical-align:middle"> strip GPS/serials</label>
<button id="b-export" title="write print + web JPEGs from picked, non-rejected grades">export picks</button>
</header>
<div id="map-panel" style="display:none;height:360px;background:#141414;border-bottom:1px solid #222;position:relative">
  <div id="map" style="height:100%;width:100%"></div>
  <div id="map-search" class="map-overlay">
    <form id="map-search-form"><input id="map-address" placeholder="Search an address or place" autocomplete="off" aria-label="Search an address or place"><button type="submit">search</button></form>
    <div id="map-search-status" aria-live="polite"></div>
    <div id="map-search-results"></div>
    <div class="map-attribution"><a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a> · search via Nominatim</div>
  </div>
  <div id="map-tools" class="map-overlay">
    <input id="map-latlon" readonly size="28" value="" title="click the map to drop a pin">
    <button id="b-map-use" title="copy coordinates to the session GPS field">use session</button>
    <button id="b-map-tag" title="apply pin location to bracket-selected images">tag selected</button>
  </div>
</div>
<header class="sub">
<span id="pills"></span>
<span id="bar"></span>
<label id="variant-control" style="display:none;font-size:12px;color:#aaa">variant
<select id="variant" title="mono (Acros) or color grade"><option value="mono">mono</option><option value="color">color</option></select></label>
<span id="help">C cull · Ctrl +/− size · ←→↑↓/hjkl move · F fullscreen · P pick · X reject · U unflag · Space grade-select · Shift+click range · N next unflagged · Enter tag · Esc back</span>
</header>
</div>
<div id="grid"></div>
<div id="cat-panel" style="display:none">
<div id="cat-bar">
<strong id="cat-title"></strong>
<span id="lib-filters" style="display:none;gap:8px;align-items:center;flex-wrap:wrap">
<input id="lib-month" size="8" placeholder="YYYY-MM" title="folder month, e.g. 2021-09">
<input id="lib-md" size="6" placeholder="MM-DD" title="capture day across years, e.g. 09-19">
<input id="lib-name" size="18" placeholder="filename" title="part of the file name">
<select id="lib-format" title="file format"><option value="">any format</option><option value="raw">raw</option><option value="jpeg">jpeg</option><option value="tiff">tiff</option><option value="png">png</option><option value="heic">heic</option><option value="image">other image</option><option value="video">video</option></select>
<select id="lib-state" title="cull mark"><option value="all">any state</option><option value="unmarked">unmarked</option><option value="keep">keep</option><option value="reject">reject</option></select>
<button id="lib-search">search</button>
</span>
<span id="otd-filters" style="display:none;gap:8px;align-items:center">
<label>On This Day (MM-DD) <input id="otd-day" size="6" placeholder="MM-DD"></label>
<button id="otd-go">show</button>
</span>
<span id="cat-status" style="color:#aaa;font-size:12px"></span>
</div>
<div id="cat-counts"></div>
<div id="cat-grid"></div>
<div id="cat-sentinel" style="height:8px"></div>
</div>
<div id="cat-modal" onclick="if(event.target===this)closeCatModal()">
  <div class="cm-box"><img id="cat-modal-img" alt="enlarged preview"><div class="cm-meta" id="cat-modal-meta"></div></div>
</div>
<div id="light"><div id="lightmeta"></div><img id="lightimg"><div id="lightcap"></div></div>
</main>
</div>
<script>
let SESS=null, ITEMS=[], FOCUS=0, FULL=false, MODE='proofs', VIEW='proofs', POLL=null, THUMB=240;
let VARIANT='mono';
let GRADE_SELECTED=new Set(), SELECT_ANCHOR=0, PREVIEW_STEMS=new Set(), FRAME_KEYWORDS={}, SHOOT_GPS='', SHOOT_TAGS=[];
let SESSIONS=[], TUNE_PREVIEW_TIMER=null, PREVIEW_BUSY=false, PREVIEW_PENDING=false, IMAGE_VERSION=0;
function escapeHtml(value){return String(value).replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
async function api(u,o){const r=await fetch(u,o);if(!r.ok)throw new Error(await r.text());return r.json();}
function setProgress(message,done=null,total=null){
  document.getElementById('job').textContent=message;
  const track=document.getElementById('progress-track'), fill=document.getElementById('progress-fill');
  const pct=document.getElementById('progress-percent');
  if(Number.isFinite(total)&&total>0&&Number.isFinite(done)){
    if(done===0&&!/ready|done|failed|error/i.test(message)){
      track.classList.add('indeterminate');fill.style.width='35%';pct.textContent='';return;
    }
    track.classList.remove('indeterminate');
    const value=Math.max(0,Math.min(1,done/total));fill.style.width=`${Math.round(value*100)}%`;
    pct.textContent=`${Math.round(value*100)}%`;
  }else{
    fill.style.width='0%';pct.textContent='';
    track.classList.toggle('indeterminate',Boolean(message)&&!/(ready|done|failed|error|select|created|no rejected)/i.test(message));
  }
}
async function loadSessions(){
  SESSIONS=await api('/api/sessions');
  const list=document.getElementById('shoot-list');
  list.innerHTML=SESSIONS.map(s=>`<button class="shoot-option${s.path===SESS?' active':''}" data-path="${escapeHtml(s.path)}">${escapeHtml(s.date)} ${escapeHtml(s.name)} <span style="color:#888">(${s.raw})</span></button>`).join('');
  list.querySelectorAll('.shoot-option').forEach(button=>button.onclick=()=>selectSession(button.dataset.path));
  if(SESSIONS.length){
    if(!SESS||!SESSIONS.some(s=>s.path===SESS))SESS=SESSIONS[0].path;
    renderSessionList();load();loadTune();
  }
  else document.getElementById('bar').textContent='no sessions — run photo import first';
}
function renderSessionList(){
  document.querySelectorAll('.shoot-option').forEach(b=>b.classList.toggle('active',b.dataset.path===SESS));
}
function selectSession(path){
  SESS=path;FOCUS=0;GRADE_SELECTED.clear();PREVIEW_STEMS.clear();SELECT_ANCHOR=0;
  renderSessionList();load();loadTune();
}
async function setMode(mode){
  clearTimeout(TUNE_PREVIEW_TIMER);
  MODE=mode;
  document.querySelectorAll('.mode-tab').forEach(b=>b.classList.toggle('active',b.dataset.mode===mode));
  if(mode==='library'||mode==='onthisday'){
    document.querySelectorAll('.mode-controls').forEach(el=>el.classList.remove('active'));
    document.getElementById('grid').style.display='none';
    document.getElementById('map-panel').style.display='none';
    document.getElementById('light').classList.remove('open');
    document.getElementById('cat-panel').style.display='block';
    document.getElementById('lib-filters').style.display=mode==='library'?'flex':'none';
    document.getElementById('otd-filters').style.display=mode==='onthisday'?'flex':'none';
    document.getElementById('cat-title').textContent=mode==='library'?'library':'on this day';
    if(mode==='library')loadLibrary(true);else loadOtd(true);
    return;
  }
  document.getElementById('cat-panel').style.display='none';
  document.getElementById('grid').style.display='';
  VIEW=mode==='proofs'?'proofs':mode==='grading'?'grading':document.getElementById('export-view').value;
  document.querySelectorAll('.mode-controls').forEach(el=>el.classList.toggle('active',el.id===`${mode}-controls`));
  if(mode==='grading')document.getElementById('filter').value='not-rejected';
  FOCUS=0;FULL=false;document.getElementById('light').classList.remove('open');
  if(mode!=='proofs')document.getElementById('map-panel').style.display='none';
  await load();
  if(mode==='grading')scheduleTunePreview(150);
}
async function load(keepFocus=true){
  const filter=MODE==='grading'?'not-rejected':document.getElementById('filter').value;
  const d=await api('/api/session?path='+encodeURIComponent(SESS)+'&view='+VIEW+'&filter='+encodeURIComponent(filter)+'&variant='+encodeURIComponent(VARIANT));
  ITEMS=d.items;
  const variantControl=document.getElementById('variant-control');
  if(variantControl)variantControl.style.display=d.dual?'':'none';
  if(!d.dual)VARIANT='mono';
  const variantSelect=document.getElementById('variant');
  if(variantSelect)variantSelect.value=VARIANT;
  if(FOCUS>=ITEMS.length)FOCUS=Math.max(0,ITEMS.length-1);
  const k=ITEMS.filter(i=>i.state==='keep').length;
  const total=d.counts.raw||0, rej=d.counts.rejects||0;
  const unflag=Math.max(0,ITEMS.length-k-(filter==='all'?rej:0));
  let info='';
  if(filter==='kept') info=`${k} picks of ${total}`;
  else if(filter==='not-rejected') info=`${k} picks · ${unflag} unselected · ${rej} rejects hidden`;
  else if(filter==='unflagged') info=`${ITEMS.length} unflagged · ${total-ITEMS.length} decided`;
  else info=`${k} picks · ${unflag} unselected · ${rej} rejects · ${ITEMS.length} shown`;
  document.getElementById('bar').textContent=`${info} (${VIEW})`;
  const pills=Object.entries(d.stages).map(([s,v])=>`<span class="pill${v?' on':''}">${s}</span>`).join('');
  const c=d.counts;
  document.getElementById('pills').innerHTML=pills+` <span style="color:#666">${d.dual?`mono=${c.graded_mono} color=${c.graded_color} `:''}targets=${c.grade_targets} graded=${c.graded} print=${c.export_print} web=${c.export_web}</span>`;
  const frameGpsValues=Object.values(d.frame_gps||{});
  const rememberedGps=d.gps||(frameGpsValues.length&&new Set(frameGpsValues).size===1?frameGpsValues[0]:'');
  const rememberedTags=[...new Set([...(d.keywords||[]),...Object.values(d.frame_keywords||{}).flat()])];
  document.getElementById('meta-cur').textContent=
    `gps: ${rememberedGps||'—'} · shift: ${d.time_shift||'—'} · kw: ${rememberedTags.join(', ')||'—'}`;
  document.getElementById('gps').value=d.gps||'';
  if(d.stock)document.getElementById('stock').value=d.stock;
  const selectedGps=[...GRADE_SELECTED].map(stem=>ITEMS.find(i=>i.stem===stem)?.frame_gps||'').filter(Boolean);
  SHOOT_GPS=GRADE_SELECTED.size?(selectedGps.length===GRADE_SELECTED.size&&new Set(selectedGps).size===1?selectedGps[0]:''):rememberedGps;
  FRAME_KEYWORDS=d.frame_keywords||{};
  // With no grade selection, show saved shoot tags plus the distinct tags
  // attached to individual frames. Clearing the selection must not hide them.
  SHOOT_TAGS=rememberedTags;
  render();
}
function setThumbSize(value){
  THUMB=Math.max(160,Math.min(900,Math.round(Number(value)/10)*10));
  document.getElementById('thumb-size').value=String(THUMB);
  document.getElementById('thumb-size-value').textContent=`${THUMB} px`;
  render();
}
function imgUrl(i){const imageView=MODE==='grading'?'grading':(VIEW==='proofs'&&PREVIEW_STEMS.has(i.stem)?'graded':VIEW);return '/img?path='+encodeURIComponent(SESS)+'&view='+imageView+'&variant='+encodeURIComponent(VARIANT)+'&file='+encodeURIComponent(i.file)+'&_v='+IMAGE_VERSION;}
function bindFigHandlers(g){
  g.querySelectorAll('.fig').forEach(el=>{
    el.onclick=e=>{
      const n=+el.dataset.n;
      if(e.shiftKey||e.ctrlKey||e.metaKey){toggleGradeSelection(n,e.shiftKey);return;}
      FOCUS=n;render();openLight();
    };
    el.querySelector('.pick-toggle').onclick=e=>{
      e.stopPropagation();toggleGradeSelection(+el.dataset.n,e.shiftKey);
    };
  });
}
function proofFilmCard(i,n){
  const st=i.state||'';
  const sel=GRADE_SELECTED.has(i.stem);
  const badge=st==='keep'?'<span class="fbadge keep">keep</span>':st==='reject'?'<span class="fbadge reject">reject</span>':'<span class="fbadge">backlog</span>';
  return `<div class="fig film-card ${st}${n===FOCUS?' focus':''}${sel?' grade-selected':''}" data-n="${n}">
    <div class="fthumb"><img loading="lazy" src="${imgUrl(i)}" alt="${escapeHtml(i.stem)}">${badge}
    <button type="button" class="pick-toggle" aria-pressed="${sel}" aria-label="${sel?'remove':'select'} ${escapeHtml(i.stem)} for grading" title="select for grading (Shift+click for a range)">[${sel?'x':' '}]</button></div></div>`;
}
function renderProofFilm(){
  const g=document.getElementById('grid');
  const stock=document.getElementById('stock').selectedOptions[0]?.textContent||'acros';
  const rows=[];
  for(let start=0;start<ITEMS.length;start+=FILM_STRIP){
    const chunk=ITEMS.slice(start,start+FILM_STRIP);
    const first=chunk[0], last=chunk[chunk.length-1];
    const roll=filmRollLabel(rows.length+1);
    const print=filmProofsPrint(first.dt,last.dt,stock);
    const cells=chunk.map((i,k)=>filmCellHtml(start+k+1,i.dt,i.offset)).join('');
    rows.push(`<div class="filmstrip"><div class="film-top"><span class="film-print">${escapeHtml(print)}</span><span class="film-roll">${roll}</span></div>
      <div class="film-frames">${chunk.map((i,k)=>proofFilmCard(i,start+k)).join('')}</div>
      <div class="film-bottom">${cells}</div></div>`);
  }
  g.innerHTML=rows.join('');
  bindFigHandlers(g);
  updateGradeSelection();
  const cur=g.querySelector('.fig.focus');
  if(cur)cur.scrollIntoView({block:'nearest'});
  if(FULL)showLight();
}
function render(){
  const g=document.getElementById('grid');
  g.classList.toggle('film-mode',MODE==='proofs');
  if(MODE==='proofs'){renderProofFilm();return;}
  g.style.setProperty('--thumb-height',`${Math.round(THUMB*220/240)}px`);
  const cols=Math.max(1,Math.floor((g.clientWidth-24+10)/(THUMB+10)));
  const stock=escapeHtml(document.getElementById('stock').selectedOptions[0]?.textContent||'acros');
  const visibleTags=GRADE_SELECTED.size
    ?[...new Set([...GRADE_SELECTED].flatMap(stem=>FRAME_KEYWORDS[stem]||[]))]
    :SHOOT_TAGS;
  const context=`${SHOOT_GPS?escapeHtml(SHOOT_GPS):'—'} / (${visibleTags.map(escapeHtml).join(', ')})`;
  const rows=[];
  for(let start=0;start<ITEMS.length;start+=cols){
    const rowCount=Math.min(cols,ITEMS.length-start);
    const edgeCells=[];
    for(let k=0;k<rowCount;k+=2){
      const n=start+k, span=Math.min(2,rowCount-k);
      const coversLast=n+span-1>=ITEMS.length-1;
      edgeCells.push(`<span class="edge-cell"><span class="edge-text">${context}</span>${coversLast?'':'<span class="edge-arrow">⟶</span>'}</span>`);
    }
    const edge=edgeCells.join('');
    const frames=ITEMS.slice(start,start+cols).map((i,offset)=>{
      const n=start+offset, number=String(n+1).padStart(3,'0');
      const rawDt=i.dt||'';
      const clockOnly=(rawDt.split(/[ T]/)[1]||'')+(i.offset||'');
      const stamp=MODE==='proofs'?(clockOnly||'—'):(rawDt+(i.offset||'')||'—');
      return `<div class="fig ${i.state}${n===FOCUS?' focus':''}${GRADE_SELECTED.has(i.stem)?' grade-selected':''}" data-n="${n}">
        <div class="frame-head"><span class="frame-stock">${stock}</span><span class="frame-time">${escapeHtml(stamp)}</span><span class="frame-no">${number}</span></div>
        <button type="button" class="pick-toggle" aria-pressed="${GRADE_SELECTED.has(i.stem)}" aria-label="${GRADE_SELECTED.has(i.stem)?'remove':'select'} ${escapeHtml(i.stem)} for grading" title="select for grading (Shift+click for a range)">[${GRADE_SELECTED.has(i.stem)?'x':' '}]</button>
        <img loading="lazy" src="${imgUrl(i)}"></div>`;
    }).join('');
    rows.push(`<div class="sheet-row" style="grid-template-columns:repeat(${cols},minmax(0,1fr))"><div class="row-note">${edge}</div>${frames}</div>`);
  }
  g.innerHTML=rows.join('');
  bindFigHandlers(g);
  updateGradeSelection();
  const cur=g.querySelector('.fig.focus');
  if(cur)cur.scrollIntoView({block:'nearest'});
  if(FULL)showLight();
}
window.addEventListener('resize',()=>{if(!FULL)render();});
function selectedStems(){return [...GRADE_SELECTED];}
function updateGradeSelection(){
  const n=GRADE_SELECTED.size;
  document.getElementById('grade-selection').textContent=n?`${n} frames selected`:'all non-rejected frames in comparison';
  document.getElementById('b-grade').textContent=MODE==='grading'?(n?`grade ${n} selected`:'grade all'):'grade';
  document.getElementById('b-grade').title=n?`render full-quality grades for the ${n} selected frames`:'render full-quality grades for every picked and undecided frame';
  document.getElementById('b-preview').textContent=MODE==='grading'?(n?`refresh ${n} selected`:'refresh all previews'):'refresh previews';
}
function toggleGradeSelection(n,range=false){
  if(!ITEMS[n])return;
  const selected=!GRADE_SELECTED.has(ITEMS[n].stem);
  const from=range?Math.min(SELECT_ANCHOR,n):n, to=range?Math.max(SELECT_ANCHOR,n):n;
  for(let i=from;i<=to;i++){
    if(selected||range)GRADE_SELECTED.add(ITEMS[i].stem);
    else GRADE_SELECTED.delete(ITEMS[i].stem);
  }
  SELECT_ANCHOR=n;FOCUS=n;render();
  if(MODE==='grading')scheduleTunePreview(500);
}
function openLight(){FULL=true;showLight();}
function closeLight(){FULL=false;document.getElementById('light').classList.remove('open');render();}
function showLight(){
  if(!FULL||!ITEMS.length)return;
  const i=ITEMS[FOCUS], L=document.getElementById('light');
  L.classList.add('open');L.classList.remove('kept','rejected');
  if(i.state)L.classList.add(i.state==='keep'?'kept':'rejected');
  document.getElementById('lightimg').src=imgUrl(i);
  document.getElementById('lightmeta').textContent='';
  document.getElementById('lightcap').textContent=`${String(FOCUS+1).padStart(3,'0')}/${String(ITEMS.length).padStart(3,'0')} → [${i.state||'unflagged'}] — P pick · X reject · U unflag · F close`;
}
async function mark(n,mark){
  const it=ITEMS[n];if(!it)return;
  const nextStem=(n+1<ITEMS.length)?ITEMS[n+1].stem:null;
  await api('/api/mark',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:SESS,stem:it.stem,mark})});
  it.state=mark==='clear'?'':mark;it.kept=mark==='keep';
  // advance to next after flagging, Lightroom-style
  if(mark!=='clear'&&n<ITEMS.length-1)FOCUS=n+1;
  render();
  // refresh counts from server without losing focus
  const filter2=document.getElementById('filter').value;
  api('/api/session?path='+encodeURIComponent(SESS)+'&view='+VIEW+'&filter='+encodeURIComponent(filter2)).then(d=>{
    ITEMS=d.items;
    if(nextStem){
      const idx=ITEMS.findIndex(i=>i.stem===nextStem);
      if(idx>=0) FOCUS=idx;
      else if(FOCUS>0) FOCUS--;
    }
    if(FOCUS>=ITEMS.length)FOCUS=Math.max(0,ITEMS.length-1);
    const k=ITEMS.filter(i=>i.state==='keep').length;
    const total=d.counts.raw||0, rej=d.counts.rejects||0;
    const unflag=Math.max(0,ITEMS.length-k-(filter2==='all'?rej:0));
    let info='';
    if(filter2==='kept') info=`${k} picks of ${total}`;
    else if(filter2==='not-rejected') info=`${k} picks · ${unflag} unselected · ${rej} rejects hidden`;
    else if(filter2==='unflagged') info=`${ITEMS.length} unflagged · ${total-ITEMS.length} decided`;
    else info=`${k} picks · ${unflag} unselected · ${rej} rejects · ${ITEMS.length} shown`;
    document.getElementById('bar').textContent=`${info} (${VIEW})`;
    render();});
}
async function run(op){
  const job=document.getElementById('job');
  if(op==='meta'&&!GRADE_SELECTED.size){setProgress('Select images with [x] before applying metadata');return;}
  const btns=[...document.querySelectorAll('header button')];
  btns.forEach(b=>b.disabled=true);
  try{
    const body={path:SESS,op};
    if(op==='meta'){body.keywords=document.getElementById('kw').value;
      body.gps=document.getElementById('gps').value;
      body.gps_stems=selectedStems();
      body.stems=selectedStems();
      body.time_shift=document.getElementById('shift').value;}
    if(op==='grade'){
      body.stock=document.getElementById('stock').value;
      if(TUNE_RANGES)await saveTune(TUNE);
      if(GRADE_SELECTED.size)body.stems=selectedStems();
    }
    if(op==='export')body.strip=document.getElementById('strip-meta').checked;
    await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    setProgress(`${op} running…`);
    POLL=setInterval(async()=>{
      try{
        const j=await api('/api/job?path='+encodeURIComponent(SESS));
        if(j.state==='running'){setProgress(j.log?`${j.op}: ${j.log}`:`${j.op} running…`,j.progress,j.total);return;}
        clearInterval(POLL);POLL=null;
        if(j.state==='done')setProgress(`${j.op} done: ${j.log}`,1,1);
        else setProgress(`${j.op} FAILED: ${j.error}`,0,1);
        if(j.op==='meta'&&j.state==='done')document.getElementById('shift').value='';
        if(j.op==='clear-tags'&&j.state==='done')document.getElementById('kw').value='';
        load();
      }catch(e){clearInterval(POLL);POLL=null;setProgress('poll error: '+e.message);}
      btns.forEach(b=>b.disabled=false);
    },1000);
  }catch(e){setProgress('start failed: '+e.message);btns.forEach(b=>b.disabled=false);}
}
document.getElementById('b-grade').onclick=()=>run('grade');
document.getElementById('b-create-shoot').onclick=async()=>{
  const stems=selectedStems();
  if(!stems.length){setProgress('Select photos with [x] first');return;}
  const name=prompt('Name this shoot (for example: reception):');
  if(!name)return;
  try{
    const result=await api('/api/create-shoot',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:SESS,stems,name})});
    await loadSessions();
    selectSession(result.path);GRADE_SELECTED.clear();PREVIEW_STEMS.clear();
    setProgress(`created shoot ${result.name} (${result.count} photos)`,1,1);
  }catch(e){setProgress('create shoot failed: '+e.message);}
};
document.getElementById('b-export').onclick=()=>run('export');
document.getElementById('variant').onchange=e=>{VARIANT=e.target.value;IMAGE_VERSION++;load();};
document.getElementById('b-meta').onclick=()=>run('meta');
document.getElementById('b-clear-tags').onclick=()=>{
  if(confirm('Clear keyword tags from this session and all current JPEG outputs?'))run('clear-tags');
};
document.getElementById('b-preview').onclick=()=>previewTargets();
document.getElementById('b-select-visible').onclick=()=>{
  ITEMS.forEach(i=>GRADE_SELECTED.add(i.stem));render();if(MODE==='grading')scheduleTunePreview(500);
};
document.getElementById('b-grade-clear').onclick=()=>{GRADE_SELECTED.clear();render();if(MODE==='grading')scheduleTunePreview(500);};
document.getElementById('b-tune-reset').onclick=async()=>{
  if(!TUNE_RANGES)return;
  const d={};for(const[k,v]of Object.entries(TUNE_RANGES))d[k]=v.default;
  await saveTune(d);loadTune();
};
let TUNE={}, TUNE_RANGES=null, TUNE_T=null;
async function loadTune(){
  if(!SESS)return;
  try{
    const t=await api('/api/tune?path='+encodeURIComponent(SESS));
    TUNE=t.params;TUNE_RANGES=t.ranges;renderTune();
  }catch(e){document.getElementById('tune').textContent='tune load failed: '+e.message;}
}
function renderTune(){
  const box=document.getElementById('tune');
  box.innerHTML=Object.entries(TUNE_RANGES).map(([k,r])=>{
    const v=TUNE[k]??r.default;
    return `<span class="tctl">${k}<input type="range" data-k="${k}" min="${r.min}" max="${r.max}" step="${r.step}" value="${v}"><b data-b="${k}">${v}</b></span>`;
  }).join('');
  box.querySelectorAll('input[type=range]').forEach(el=>{
    el.oninput=()=>{
      const k=el.dataset.k;TUNE[k]=parseFloat(el.value);
      box.querySelector(`[data-b="${k}"]`).textContent=el.value;
      clearTimeout(TUNE_T);TUNE_T=setTimeout(()=>saveTune(TUNE),400);
      if(MODE==='grading')scheduleTunePreview();
    };
  });
}
async function saveTune(p){
  await api('/api/tune',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:SESS,params:p??TUNE})});
}
async function previewTargets(){
  if(!ITEMS.length)return;
  if(PREVIEW_BUSY){PREVIEW_PENDING=true;return;}
  PREVIEW_BUSY=true;
  try{
    await saveTune(TUNE);
    const stems=MODE==='grading'?(GRADE_SELECTED.size?selectedStems():ITEMS.map(i=>i.stem)):selectedStems();
    if(!stems.length)stems.push(ITEMS[FOCUS].stem);
    const stock=document.getElementById('stock').value;
    const job=document.getElementById('job');
    setProgress(`rendering ${stems.length} grading preview${stems.length===1?'':'s'}…`,0,stems.length);
    await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:SESS,op:'preview',stems,stock})});
    const iv=setInterval(async()=>{
      const j=await api('/api/job?path='+encodeURIComponent(SESS));
      if(j.state==='running'){setProgress(j.log?`preview: ${j.log}`:`rendering ${stems.length} previews…`,j.progress,j.total);return;}
      clearInterval(iv);
      if(j.state==='done'){PREVIEW_STEMS=new Set(stems);IMAGE_VERSION++;}
      if(j.state==='done')setProgress(`grading previews ready: ${j.log}`,1,1);
      else setProgress(`preview FAILED: ${j.error}`,0,1);
      PREVIEW_BUSY=false;load();
      if(PREVIEW_PENDING){PREVIEW_PENDING=false;scheduleTunePreview(100);}
    },1000);
  }catch(e){PREVIEW_BUSY=false;setProgress('preview failed: '+e.message);if(PREVIEW_PENDING){PREVIEW_PENDING=false;scheduleTunePreview(100);}}
}
function scheduleTunePreview(delay=1200){clearTimeout(TUNE_PREVIEW_TIMER);TUNE_PREVIEW_TIMER=setTimeout(()=>previewTargets(),delay);}
// --- Library + On This Day cull modes (GSD-320): catalog rows, same marks ---
let CAT_PAGE=1, CAT_LOCK=false, CAT_DONE=false, CAT_OBS=null;
function todayMd(){const d=new Date(),p=n=>String(n).padStart(2,'0');return p(d.getMonth()+1)+'-'+p(d.getDate());}
function thumbUrlFor(f){return f.thumb||(f.links&&f.links.thumb)||('/api/thumb?source='+encodeURIComponent(f.source||'')+'&path='+encodeURIComponent(f.relative_path||''));}
function largeUrlFor(f){const small=thumbUrlFor(f);return f.thumb_large||(f.links&&f.links.thumb_large)||(small+(small.includes('?')?'&':'?')+'edge=1024');}
function fmtSize(n){if(!n)return 'size unknown';if(n>=1048576)return (n/1048576).toFixed(1)+' MB';return Math.round(n/1024)+' KB';}
function openCatModal(card){
  document.getElementById('cat-modal-img').src=card.dataset.large;
  document.getElementById('cat-modal-meta').innerHTML='<b>'+escapeHtml(card.dataset.name)+'</b><br>captured '+escapeHtml(card.dataset.dt||'unknown')+' · '+escapeHtml(card.dataset.source||'')+' · '+fmtSize(+card.dataset.size)+'<br>folder '+escapeHtml(card.dataset.folder||'—');
  document.getElementById('cat-modal').classList.add('open');
}
function closeCatModal(){document.getElementById('cat-modal').classList.remove('open');}
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeCatModal();});
function catCard(f,extra){
  const st=f.cull_state||'';
  const small=thumbUrlFor(f), big=largeUrlFor(f);
  return `<article class="ccard ${st}" data-source="${escapeHtml(f.source||'')}" data-path="${escapeHtml(f.relative_path||'')}" data-large="${escapeHtml(big)}" data-name="${escapeHtml(f.filename||f.relative_path||'')}" data-dt="${escapeHtml(f.dt||'')}" data-size="${escapeHtml(f.size_bytes||0)}" data-folder="${escapeHtml(f.folder||'')}">
    <img class="cthumb" loading="lazy" src="${escapeHtml(small)}" alt="${escapeHtml(f.filename||f.relative_path||'')}" onclick="openCatModal(this.closest('.ccard'))">
    <div class="cbadges"><span class="cstate ${st}">${escapeHtml(st||'unmarked')}</span><span style="color:#888;font-weight:400;letter-spacing:0;text-transform:none">${escapeHtml((f.dt||'').slice(11,16))}</span></div>
    <div class="cname" title="${escapeHtml(f.relative_path||'')}">${escapeHtml(f.filename||f.relative_path||'')}</div>
    <div class="csub">${escapeHtml((f.dt||'').slice(0,10))} · ${escapeHtml(f.source||'')}${extra||''}</div>
    <div class="cacts"><button onclick="markCatCard(this,'keep',event)">keep</button><button onclick="markCatCard(this,'reject',event)">reject</button><button onclick="markCatCard(this,'clear',event)">clear</button></div>
  </article>`;
}
// --- GSD-328 filmstrip rows (design/elyx/screens/library.elyx + cull-proofs.elyx) ---
const FILM_STRIP=4, FILM_UNKNOWN_TIME='—:—:—';
function filmRollLabel(n){return 'R'+String(n).padStart(2,'0');}
function filmDate(dt){return String(dt||'').slice(0,10);}
function filmRange(firstDt,lastDt){const a=filmDate(firstDt)||'—', b=filmDate(lastDt)||'—';return a===b?a:a+' ⟶ '+b;}
function filmEdgePrint(firstDt,lastDt){return filmRange(firstDt,lastDt)+' · TRI-X PAN · SAFETY FILM · TRI-X PAN · SAFETY FILM';}
function filmProofsPrint(firstDt,lastDt,stock){const r=filmRange(firstDt,lastDt), s=String(stock||'acros').toUpperCase();return r+' · '+s+' · SAFETY FILM · '+r+' · '+s+' · SAFETY FILM';}
function filmClock(dt,offset){const t=String(dt||'').slice(11,19);return t?t+(offset||''):FILM_UNKNOWN_TIME;}
function filmCellHtml(index,dt,offset,cls=''){
  return `<div class="film-cell${cls}"><span class="edge-no">${String(index).padStart(3,'0')}</span><span class="edge-time">${escapeHtml(filmClock(dt,offset))}</span><span class="edge-arrow">⟶</span></div>`;
}
function libBadge(f){
  const st=f.cull_state||'';
  if(st==='keep')return {cls:'keep',text:'keep'};
  if(st==='reject')return {cls:'reject',text:'reject'};
  if(f.session_ref)return {cls:'session',text:'in_session'};
  if(f.date_trusted===false)return {cls:'needs',text:'needs_date_fix'};
  return {cls:'',text:'backlog'};
}
function filmCard(f,n){
  const st=f.cull_state||'';
  const small=thumbUrlFor(f), big=largeUrlFor(f);
  const badge=libBadge(f);
  const name=escapeHtml(f.filename||f.relative_path||'');
  return `<article class="fcard ${escapeHtml(st)}" data-n="${n}" data-source="${escapeHtml(f.source||'')}" data-path="${escapeHtml(f.relative_path||'')}" data-large="${escapeHtml(big)}" data-name="${name}" data-dt="${escapeHtml(f.dt||'')}" data-size="${escapeHtml(f.size_bytes||0)}" data-folder="${escapeHtml(f.folder||'')}" data-session="${escapeHtml(f.session_ref||'')}" data-trusted="${f.date_trusted===false?'0':'1'}">
    <div class="fthumb"><img loading="lazy" src="${escapeHtml(small)}" alt="${name}" onclick="openCatModal(this.closest('.fcard'))"><span class="fbadge ${badge.cls}">${badge.text}</span>
      <div class="cacts"><button onclick="markCatCard(this,'keep',event)">keep</button><button onclick="markCatCard(this,'reject',event)">reject</button><button onclick="markCatCard(this,'clear',event)">clear</button></div>
    </div>
  </article>`;
}
function libFilmStrips(frames){
  const out=[];
  for(let start=0;start<frames.length;start+=FILM_STRIP){
    const chunk=frames.slice(start,start+FILM_STRIP);
    const first=chunk[0], last=chunk[chunk.length-1];
    const roll=filmRollLabel(out.length+1);
    const cells=chunk.map((f,i)=>filmCellHtml(start+i+1,f.dt,'')).join('');
    out.push(`<div class="filmstrip"><div class="film-top"><span class="film-print">${escapeHtml(filmEdgePrint(first.dt,last.dt))}</span><span class="film-roll">${roll}</span></div>
      <div class="film-frames">${chunk.map((f,i)=>filmCard(f,start+i+1)).join('')}</div>
      <div class="film-bottom">${cells}</div></div>`);
  }
  return out.join('');
}
function applyCatMark(card,state){
  card.classList.remove('keep','reject');
  if(state==='keep')card.classList.add('keep');
  if(state==='reject')card.classList.add('reject');
  const badge=card.querySelector('.cstate');
  if(badge){badge.textContent=state||'unmarked';badge.className='cstate '+(state||'');}
  const fbadge=card.querySelector('.fbadge');
  if(fbadge){
    const b=state==='keep'?{cls:'keep',text:'keep'}:state==='reject'?{cls:'reject',text:'reject'}:libBadge({cull_state:'',session_ref:card.dataset.session,date_trusted:card.dataset.trusted!=='0'});
    fbadge.textContent=b.text;fbadge.className='fbadge '+b.cls;
  }
}
async function markCatCard(btn,state,ev){
  if(ev)ev.stopPropagation();
  const card=btn.closest('.ccard,.fcard');
  if(!card)return;
  try{
    const d=await api('/api/cull-mark',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({source:card.dataset.source,path:card.dataset.path,state,mark_source:MODE})});
    applyCatMark(card,d.cull_state||'');
    const st=document.getElementById('cat-status');
    if(st)st.textContent='marked '+(d.cull_state||'unmarked')+' — '+String(d.relative_path||'').split('/').pop();
  }catch(e){
    const st=document.getElementById('cat-status');
    if(st)st.textContent='mark failed: '+e.message;
  }
}
function libQuery(page){
  const p=new URLSearchParams();
  const put=(k,id)=>{const v=document.getElementById(id).value.trim();if(v)p.set(k,v);};
  put('month','lib-month');put('month_day','lib-md');put('filename','lib-name');
  const fc=document.getElementById('lib-format').value;if(fc)p.set('frame_class',fc);
  const st=document.getElementById('lib-state').value;if(st&&st!=='all')p.set('state',st);
  p.set('page',String(page));p.set('page_size','60');
  return p;
}
async function loadLibrary(reset){
  if(reset){CAT_PAGE=1;CAT_DONE=false;CAT_LOCK=false;document.getElementById('cat-grid').innerHTML='<div class="film-list" id="lib-grid"></div>';}
  if(CAT_LOCK||CAT_DONE)return;
  CAT_LOCK=true;
  const grid=document.getElementById('lib-grid');
  try{
    const d=await api('/api/library?'+libQuery(CAT_PAGE).toString());
    if(!d.initialized){document.getElementById('cat-grid').innerHTML='<div class="cnote">catalog not initialized — run photo catalog init</div>';document.getElementById('cat-counts').textContent='';return;}
    const c=d.counts||{};
    document.getElementById('cat-counts').textContent=`${Number(d.total).toLocaleString()} scanned · unmarked ${Number(c.unmarked||0).toLocaleString()} · keep ${Number(c.keep||0).toLocaleString()} · reject ${Number(c.reject||0).toLocaleString()}`;
    grid.insertAdjacentHTML('beforeend',libFilmStrips(d.frames));
    if(!d.has_more){CAT_DONE=true;if(d.total)grid.insertAdjacentHTML('beforeend','<div class="cnote">end of results · showing '+grid.querySelectorAll('.fcard').length+' of '+Number(d.total).toLocaleString()+'</div>');}
    CAT_PAGE=d.page+1;
    document.getElementById('cat-status').textContent=d.total?`showing ${grid.querySelectorAll('.fcard').length} of ${Number(d.total).toLocaleString()}`:'no frames match those filters';
  }catch(e){document.getElementById('cat-status').textContent='library failed: '+e.message;}
  finally{CAT_LOCK=false;}
}
async function loadOtd(reset){
  const input=document.getElementById('otd-day');
  const md=input.value.trim()||todayMd();
  input.value=md;
  document.getElementById('cat-grid').innerHTML='';
  document.getElementById('cat-counts').textContent='';
  document.getElementById('cat-status').textContent='loading…';
  try{
    const d=await api('/api/on-this-day?month_day='+encodeURIComponent(md));
    if(!d.initialized){document.getElementById('cat-grid').innerHTML='<div class="cnote">catalog not initialized — run photo catalog init</div>';return;}
    const years=d.years||[];
    document.getElementById('cat-grid').innerHTML=years.length?years.map(y=>{
      if(y.frames.length)return `<section class="year-group"><h2>${y.year} <span class="count">${y.frame_count} frames</span></h2><div class="cgrid">${y.frames.map(f=>catCard(f,'')).join('')}</div></section>`;
      if(y.status==='no_frames')return `<section class="year-group"><h2>${y.year}</h2><div class="cnote">no frames on ${escapeHtml(d.month_day)} — month scanned (${y.files_in_month} files)</div></section>`;
      return `<section class="year-group"><h2>${y.year}</h2><div class="cnote" style="color:#ffcc80">coverage gap: ${escapeHtml(y.status==='month_not_scanned'?'month not scanned':'year not in catalog')}</div></section>`;
    }).join(''):'<div class="cnote">no catalog years yet</div>';
    document.getElementById('cat-status').textContent=`${d.total} frames on ${d.month_day}`;
  }catch(e){document.getElementById('cat-status').textContent='on this day failed: '+e.message;}
}
document.getElementById('lib-search').onclick=()=>loadLibrary(true);
['lib-month','lib-md','lib-name'].forEach(id=>document.getElementById(id).addEventListener('keydown',e=>{if(e.key==='Enter')loadLibrary(true);}));
document.getElementById('lib-format').onchange=()=>loadLibrary(true);
document.getElementById('lib-state').onchange=()=>loadLibrary(true);
document.getElementById('otd-go').onclick=()=>loadOtd(true);
document.getElementById('otd-day').addEventListener('keydown',e=>{if(e.key==='Enter')loadOtd(true);});
if('IntersectionObserver' in window){
  CAT_OBS=new IntersectionObserver(entries=>{if(entries.some(en=>en.isIntersecting)&&MODE==='library')loadLibrary(false);},{rootMargin:'300px'});
  CAT_OBS.observe(document.getElementById('cat-sentinel'));
}
document.getElementById('mode-nav').querySelectorAll('.mode-tab').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
document.getElementById('b-sidebar-toggle').onclick=()=>document.getElementById('sidebar').classList.toggle('collapsed');
document.getElementById('export-view').onchange=e=>{if(MODE==='export'){VIEW=e.target.value;load();}};
document.getElementById('filter').onchange=()=>{FOCUS=0;FULL=false;document.getElementById('light').classList.remove('open');load();};
document.getElementById('thumb-size').oninput=e=>setThumbSize(e.target.value);
document.getElementById('stock').onchange=()=>{
  if(!ITEMS.length)return;
  if(MODE==='grading')scheduleTunePreview(100);
};
function move(d){
  if(!ITEMS.length)return;
  const cols=MODE==='proofs'?FILM_STRIP:Math.max(1,Math.floor(document.getElementById('grid').offsetWidth/(THUMB+10)));
  if(d==='left')FOCUS=Math.max(0,FOCUS-1);
  if(d==='right')FOCUS=Math.min(ITEMS.length-1,FOCUS+1);
  if(d==='up')FOCUS=Math.max(0,FOCUS-cols);
  if(d==='down')FOCUS=Math.min(ITEMS.length-1,FOCUS+cols);
  render();
}
function nextUnflagged(dir=1){
  if(!ITEMS.length)return;
  const start=FOCUS;
  for(let i=1;i<=ITEMS.length;i++){
    const idx=(start+dir*i+ITEMS.length)%ITEMS.length;
    if(ITEMS[idx].state===''){FOCUS=idx;render();if(FULL)showLight();return;}
  }
}
document.addEventListener('keydown',e=>{
  if(e.ctrlKey&&['+','=','-','_'].includes(e.key)){
    e.preventDefault();setThumbSize(THUMB+(e.key==='-'||e.key==='_'?-20:20));return;
  }
  if(!ITEMS.length)return;
  if(e.target.tagName==='SELECT')return;
  const k=e.key;
  if(e.target.tagName==='INPUT'){
    if(k==='Enter'){run('meta');e.preventDefault();}
    return;
  }
  if(FULL&&k==='Escape'){closeLight();e.preventDefault();return;}
  if(k==='ArrowLeft'||k==='h'){move('left');e.preventDefault();}
  else if(k==='ArrowRight'||k==='l'){move('right');e.preventDefault();}
  else if(k==='ArrowUp'||k==='k'){move('up');e.preventDefault();}
  else if(k==='ArrowDown'||k==='j'){move('down');e.preventDefault();}
  else if(k==='f'||k==='F'){FULL?closeLight():openLight();e.preventDefault();}
  else if(k==='Enter'){run('meta');e.preventDefault();}
  else if(k==='p'||k==='P'||k==='1'){mark(FOCUS,'keep');}
  else if(k==='x'||k==='X'||k==='0'||k==='Delete'){mark(FOCUS,'reject');}
  else if(k==='u'||k==='U'||k==='Backspace'){mark(FOCUS,'clear');}
  else if(k===' '){if(!e.repeat)toggleGradeSelection(FOCUS);e.preventDefault();}
  else if(k==='n'){nextUnflagged(1);e.preventDefault();}
  else if(k==='N'){nextUnflagged(-1);}
  else if(k==='c'||k==='C'){document.getElementById('b-cull').click();e.preventDefault();}
});
let MAP=null, MAP_MARKER=null;
function parseLatLon(text){
  if(!text)return null;
  const m=text.match(/(-?\\d+\\.\\d+)[,\\s]+(-?\\d+\\.\\d+)/);
  if(m)return [parseFloat(m[1]),parseFloat(m[2])];
  return null;
}
function setMapLocation(lat,lon){
  const coords=[Number(lat),Number(lon)];
  if(!coords.every(Number.isFinite))return;
  if(MAP_MARKER)MAP_MARKER.setLatLng(coords);
  else MAP_MARKER=L.marker(coords).addTo(MAP);
  MAP.setView(coords,15);
  const value=`${coords[0].toFixed(6)}, ${coords[1].toFixed(6)}`;
  document.getElementById('map-latlon').value=value;
  document.getElementById('gps').value=value;
  SHOOT_GPS=value;
  render();
}
function currentMapCoords(){
  if(!ITEMS.length)return null;
  const item=ITEMS[FOCUS]||{};
  return parseLatLon(item.frame_gps) || parseLatLon(document.getElementById('gps').value.trim());
}
function initMap(){
  if(MAP)return;
  let lat=39.8283, lon=-98.5795, zoom=3;
  const coords=currentMapCoords();
  if(coords){lat=coords[0];lon=coords[1];zoom=13;}
  MAP=L.map('map').setView([lat,lon],zoom);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{
    attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    maxZoom:19
  }).addTo(MAP);
  MAP.on('click',e=>setMapLocation(e.latlng.lat,e.latlng.lng));
  if(coords){
    MAP_MARKER=L.marker([lat,lon]).addTo(MAP);
    const item=ITEMS[FOCUS]||{};
    document.getElementById('map-latlon').value=item.frame_gps || document.getElementById('gps').value;
  }
}
function centerMap(){
  if(!MAP)return;
  const coords=currentMapCoords();
  if(coords){
    MAP.setView(coords,13);
    if(MAP_MARKER) MAP_MARKER.setLatLng(coords);
    else MAP_MARKER=L.marker(coords).addTo(MAP);
    const item=ITEMS[FOCUS]||{};
    document.getElementById('map-latlon').value=item.frame_gps || document.getElementById('gps').value;
  }
}
document.getElementById('b-map-toggle').onclick=()=>{
  const p=document.getElementById('map-panel');
  const show=p.style.display==='none';
  p.style.display=show?'block':'none';
  if(show) setTimeout(()=>{initMap();MAP&&MAP.invalidateSize();centerMap();},10);
  else centerMap();
};
document.getElementById('b-map-use').onclick=()=>{
  const v=document.getElementById('map-latlon').value;
  if(v){document.getElementById('gps').value=v;SHOOT_GPS=v;render();}
};
document.getElementById('b-map-tag').onclick=()=>{
  if(!GRADE_SELECTED.size){setProgress('Select images with [x] before applying GPS');return;}
  const v=document.getElementById('map-latlon').value;
  if(!v){setProgress('Search an address or drop a pin first');return;}
  document.getElementById('gps').value=v;SHOOT_GPS=v;render();
  run('meta');
};
document.getElementById('map-search-form').onsubmit=async e=>{
  e.preventDefault();
  const query=document.getElementById('map-address').value.trim();
  const status=document.getElementById('map-search-status');
  const results=document.getElementById('map-search-results');
  results.replaceChildren();
  if(query.length<3){status.textContent='Enter at least 3 characters.';return;}
  status.textContent='Searching…';
  try{
    const matches=await api('/api/geocode?q='+encodeURIComponent(query));
    if(!matches.length){status.textContent='No matching places found.';return;}
    status.textContent='Choose a result to drop the pin:';
    matches.forEach(place=>{
      const button=document.createElement('button');
      button.type='button';button.className='map-result';button.textContent=place.name;
      button.onclick=()=>{
        setMapLocation(place.lat,place.lon);
        status.textContent=`Pinned: ${place.name}`;
        results.replaceChildren();
      };
      results.append(button);
    });
  }catch(err){status.textContent=`Search failed: ${err.message}`;}
};
document.getElementById('light').onclick=e=>{if(e.target.id==='light')closeLight();};
document.getElementById('none').onclick=async()=>{await api('/api/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:SESS})});FOCUS=0;load();};
function formatBytes(n){
  if(n<1024)return `${n} B`;
  const units=['KB','MB','GB','TB'];let v=n/1024,i=0;
  while(v>=1024&&i<units.length-1){v/=1024;i++;}
  return `${v.toFixed(v>=10?0:1)} ${units[i]}`;
}
document.getElementById('b-delete-rejected').onclick=async()=>{
  if(!SESS)return;
  try{
    const m=await api('/api/rejected?path='+encodeURIComponent(SESS));
    if(m.blocked&&m.blocked.length){setProgress('cannot purge: '+m.blocked.join('; '));return;}
    const waiting=(m.waiting||[]).length;
    if(!m.files){
      setProgress(waiting?`${waiting} rejected image${waiting===1?'':'s'} still in cooling-off (${m.cooling_off_days} days) — nothing can be purged yet`:'no purge-eligible rejected image files');
      return;
    }
    const warning=`Permanently delete ${m.images} rejected image${m.images===1?'':'s'} from this session?\\n\\n`+
      `This deletes ${m.raw} RAF${m.raw===1?'':'s'} and ${m.derivatives} derived JPEG${m.derivatives===1?'':'s'} `+
      `(${formatBytes(m.bytes)}) from internal storage.\\n\\nThis cannot be undone. The SD card is not touched.`+
      (waiting?`\\n\\n${waiting} more rejected image${waiting===1?'':'s'} still in cooling-off (${m.cooling_off_days} days) will be kept.`:'');
    if(!confirm(warning)){setProgress('ready');return;}
    const btns=[...document.querySelectorAll('header button')];btns.forEach(b=>b.disabled=true);
    setProgress(`purging ${m.files} rejected files…`);
    try{
      const d=await api('/api/delete-rejected',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({path:SESS,confirm:'DELETE',expected_files:m.files})});
      GRADE_SELECTED.clear();FOCUS=0;
      setProgress(d.errors.length?`purged ${d.files} files; ${d.errors.length} errors — check log`:
        `purged ${d.raw} RAFs + ${d.derivatives} JPEGs · recovered ${formatBytes(d.bytes)}`,1,1);
      await load();
    }finally{btns.forEach(b=>b.disabled=false);}
  }catch(e){setProgress('delete failed: '+e.message);}
};
document.getElementById('b-cull').onclick=async()=>{
  setMode('proofs');
  document.getElementById('filter').value='unflagged';
  setThumbSize(720);
  await load();
  if(!ITEMS.length)return;
  const idx=ITEMS.findIndex(i=>i.state==='');
  FOCUS=idx>=0?idx:0;
  render();
  openLight();
};
document.getElementById('b-import-toggle').onclick=()=>{
  const p=document.getElementById('import-panel');
  const show=p.style.display==='none';
  p.style.display=show?'block':'none';
  if(show)detectCards();
};
document.getElementById('b-import-advanced').onclick=()=>{
  const p=document.getElementById('imp-advanced');
  p.style.display=p.style.display==='none'?'flex':'none';
};
async function detectCards(){
  const st=document.getElementById('imp-status'), source=document.getElementById('imp-source');
  st.textContent='detecting cards…';
  try{
    const cards=await api('/api/cards');
    if(cards.length){
      if(!source.value.trim())source.value=cards[0].path;
      st.textContent=cards.map(c=>`${c.name}: ${c.count} RAF`).join(' · ');
    }else st.textContent='no card detected — enter a source folder';
  }catch(e){st.textContent='card detection failed: '+e.message;}
}
function pollProofs(path){
  const job=document.getElementById('imp-job');
  const iv=setInterval(async()=>{
    try{
      const j=await api('/api/job?path='+encodeURIComponent(path));
      if(j.state==='running'){setProgress(j.log||'offload verified · generating proofs…',j.progress,j.total);return;}
      clearInterval(iv);
      if(j.state==='done')setProgress(`proofs ready: ${j.log}`,1,1);
      else setProgress(`offload complete · proofs FAILED: ${j.error}`,0,1);
      if(SESS===path)load();
    }catch(e){clearInterval(iv);setProgress('proof poll error: '+e.message);}
  },1000);
}
document.getElementById('b-do-import').onclick=async()=>{
  const job=document.getElementById('imp-job'), button=document.getElementById('b-do-import');
  const source=document.getElementById('imp-source').value.trim();
  if(!source){setProgress('insert a card or enter a source folder');return;}
  button.disabled=true;
  try{
    await api('/api/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
      source,
      correct_dt:document.getElementById('imp-correct').value.trim()||null,
      gps:document.getElementById('imp-gps').value.trim()||null,
      name:document.getElementById('imp-name').value.trim()||null})});
    setProgress('reading card metadata…');
    const iv=setInterval(async()=>{
      try{
        const j=await api('/api/job?path='+encodeURIComponent(source));
        if(j.state==='running'){setProgress(j.log||'importing…',j.progress,j.total);return;}
        clearInterval(iv);button.disabled=false;
        if(j.state!=='done'){setProgress(`import FAILED: ${j.error}`,0,1);return;}
        setProgress(j.log,1,1);
        await loadSessions();
        if(j.session){
          selectSession(j.session);pollProofs(j.session);
        }
      }catch(e){clearInterval(iv);button.disabled=false;setProgress('import poll error: '+e.message);}
    },1000);
  }catch(e){button.disabled=false;setProgress('import failed: '+e.message);}
};
const PAGE_QP=new URLSearchParams(location.search);
const WANT_SESSION=PAGE_QP.get('session');
const WANT_MODE=PAGE_QP.get('mode')||'';
const WANT_MD=PAGE_QP.get('month_day')||PAGE_QP.get('day')||'';
if(WANT_SESSION)SESS=WANT_SESSION;
if(WANT_MD)document.getElementById('otd-day').value=WANT_MD;
loadSessions();
if(WANT_MODE==='library'||WANT_MODE==='onthisday')setMode(WANT_MODE);
</script></body></html>
"""

STRIP_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>photo date strip</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0}
header{padding:10px 16px;background:#1a1a1a;display:flex;gap:16px;align-items:center;border-bottom:1px solid #333;flex-wrap:wrap}
a{color:#9ccc9c}
select,button,input{background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 10px;font-size:14px}
button{cursor:pointer}button:hover{background:#333}
#months{display:flex;gap:6px;flex-wrap:wrap;padding:10px 16px;background:#141414;border-bottom:1px solid #252525}
.month-btn.active{background:#365336;border-color:#79a879}
#otd{padding:10px 16px;background:#141414;border-bottom:1px solid #252525;font-size:13px}
#strip{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;padding:12px 16px}
.day-panel{background:#000;border:1px solid #2a2a2a;border-radius:8px;min-height:220px}
.day-panel.selected{border-color:#9ccc9c}
.day-head{display:flex;justify-content:space-between;padding:8px 10px;border-bottom:1px solid #222;font:600 12px ui-monospace,monospace;text-transform:uppercase;letter-spacing:.12em}
.day-role{color:#9ccc9c}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;padding:10px}
.card{background:#000;border:1px solid #2a2a2a;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;cursor:pointer}
.card.corrected{background:#142514;border-color:#3f6a3f}
.card.hit{outline:1px solid #6fa8dc;box-shadow:0 0 0 2px #1d2f44}
.card img.thumb{width:100%;height:150px;object-fit:cover;display:block;background:#0a0a0a}
.badges{display:flex;justify-content:space-between;gap:6px;padding:6px 8px 0;font:600 10px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}
.state{padding:1px 5px;border-radius:4px;background:#222;color:#ddd}
.state.corrected{background:#1b3a1b;color:#b7e4b7}
.date-label{color:#888;font-weight:400;letter-spacing:0;text-transform:none}
.fname{padding:6px 8px 0;font:12px ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fsub{padding:2px 8px 8px;color:#888;font-size:11px}
.empty{padding:10px;color:#777;font-size:12px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.86);display:none;align-items:center;justify-content:center;z-index:50;padding:20px}
.modal.open{display:flex}
.modal-box{background:#141414;border:1px solid #333;border-radius:8px;max-width:min(1100px,96vw);max-height:94vh;overflow:auto}
.modal-box img{display:block;max-width:100%;max-height:70vh;margin:0 auto;background:#000}
.modal-meta{padding:10px 12px;font:12px ui-monospace,monospace;color:#bbb;line-height:1.5}
@media(max-width:800px){#strip{grid-template-columns:1fr}}
</style></head><body>
<header>
<strong>date strip</strong>
<a href="/">cull UI</a>
<a href="/today">on this day</a>
<label>source <select id="source"><option value="">(all sources)</option></select></label>
<label>day <input id="day" size="12" placeholder="YYYY-MM-DD"></label>
<button id="b-day">show day</button>
<span id="status" style="color:#aaa;font-size:12px"></span>
</header>
<div id="months"></div>
<div id="otd">
  <label>On This Day (MM-DD) <input id="otd-day" size="6" placeholder="08-13"></label>
  <button id="b-otd">show</button>
  <div id="otd-result" style="margin-top:8px"></div>
</div>
<div id="strip"></div>
<div id="modal" class="modal" onclick="if(event.target===this)closeModal()">
  <div class="modal-box">
    <img id="modal-img" alt="enlarged preview">
    <div class="modal-meta" id="modal-meta"></div>
  </div>
</div>
<script>
let SELECTED_MONTH=null, SELECTED_DAY=null;
const QP=new URLSearchParams(location.search);
const QDAY=QP.get('day')||'', QFRAME=QP.get('frame')||'';
function esc(v){return String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
async function api(u){const r=await fetch(u);if(!r.ok)throw new Error(await r.text());return r.json();}
function setStatus(t){document.getElementById('status').textContent=t;}
function fmtBytes(n){if(!n)return 'size unknown';if(n>=1048576)return (n/1048576).toFixed(1)+' MB';return Math.round(n/1024)+' KB';}
function thumbFor(f){return f.thumb||('/api/thumb?source='+encodeURIComponent(f.source)+'&path='+encodeURIComponent(f.relative_path));}
function largeFor(f){return f.thumb_large||(thumbFor(f)+(thumbFor(f).includes('?')?'&':'?')+'edge=1024');}
function openModal(el){
  document.getElementById('modal-img').src=el.dataset.large;
  document.getElementById('modal-meta').innerHTML=
    '<b>'+esc(el.dataset.name)+'</b><br>captured '+esc(el.dataset.dt)+'<br>source '+esc(el.dataset.source)+' · '+fmtBytes(+el.dataset.size)+'<br>folder '+esc(el.dataset.folder||'—');
  document.getElementById('modal').classList.add('open');
}
function closeModal(){document.getElementById('modal').classList.remove('open');}
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeModal();});
async function loadMonths(){
  const d=await api('/api/months');
  const box=document.getElementById('months');
  if(!d.initialized){box.innerHTML='<span class="empty">catalog not initialized — run photo catalog init</span>';return;}
  const src=document.getElementById('source').value;
  const list=(d.months||[]).filter(m=>!src||true);
  box.innerHTML=list.length?list.map(m=>
    `<button class="month-btn${m.month===SELECTED_MONTH?' active':''}" data-month="${esc(m.month)}">${esc(m.month)} <span style="color:#888">${m.files}</span></button>`
  ).join(''):'<span class="empty">no dated frames in catalog</span>';
  box.querySelectorAll('.month-btn').forEach(b=>b.onclick=()=>{
    SELECTED_MONTH=b.dataset.month;SELECTED_DAY=null;
    document.getElementById('day').value='';
    loadMonths();loadStrip('month='+encodeURIComponent(SELECTED_MONTH));
  });
}
function frameCard(f){
  const hit=QFRAME&&f.relative_path===QFRAME?' hit':'';
  const badge=f.user_corrected?'<span class="state corrected" title="user corrected">corrected</span>':'<span class="state">'+esc(f.date_source||'')+'</span>';
  return `<article class="card${f.user_corrected?' corrected':''}${hit}" onclick="openModal(this)" data-large="${esc(largeFor(f))}" data-name="${esc(f.filename||f.relative_path)}" data-dt="${esc(f.dt||'')}" data-source="${esc(f.source||'')}" data-size="${esc(f.size_bytes||0)}" data-folder="${esc(f.folder||'')}">
    <img class="thumb" loading="lazy" src="${esc(thumbFor(f))}" alt="${esc(f.filename||f.relative_path)}">
    <div class="badges">${badge}<span class="date-label">${esc((f.dt||'').slice(11,16))}</span></div>
    <div class="fname" title="${esc(f.relative_path)}">${esc(f.filename||f.relative_path)}</div>
    <div class="fsub">${esc((f.dt||'').slice(0,10))} · ${esc(f.source||'')} · ${esc(f.frame_class||'')}</div>
  </article>`;
}
function renderStrip(d){
  const box=document.getElementById('strip');
  if(!d.initialized){box.innerHTML='<div class="empty">catalog not initialized</div>';return;}
  if(!d.days.length){box.innerHTML='<div class="empty">no dated frames for that selection</div>';return;}
  box.innerHTML=d.days.map(day=>`<section class="day-panel${day.role==='selected'?' selected':''}">
    <div class="day-head"><span class="day-role">${esc(day.role)}</span><span>${esc(day.date)}</span><span>${day.count} files</span></div>
    ${day.frames.length?`<div class="grid">${day.frames.map(frameCard).join('')}</div>`:'<div class="empty">no frames</div>'}
  </section>`).join('');
}
async function loadStrip(query){
  setStatus('loading…');
  try{
    const d=await api('/api/strip?'+query);
    SELECTED_DAY=d.selected_day||SELECTED_DAY;
    if(d.selected_day)document.getElementById('day').value=d.selected_day;
    renderStrip(d);
    setStatus(d.selected_day?`selected ${d.selected_day}`:'no frames');
  }catch(e){setStatus('strip failed: '+e.message);}
}
document.getElementById('b-day').onclick=()=>{
  const v=document.getElementById('day').value.trim();
  if(!v){setStatus('enter YYYY-MM-DD');return;}
  SELECTED_DAY=v;SELECTED_MONTH=null;loadStrip('day='+encodeURIComponent(v));
};
document.getElementById('b-otd').onclick=()=>{
  // On This Day is a mode inside the cull UI (GSD-320); one implementation.
  const md=document.getElementById('otd-day').value.trim();
  if(!/^[0-9]{1,2}-[0-9]{1,2}$/.test(md)){document.getElementById('otd-result').textContent='enter MM-DD';return;}
  location.href='/?mode=onthisday&month_day='+encodeURIComponent(md);
};
if(QDAY){document.getElementById('day').value=QDAY;loadStrip('day='+encodeURIComponent(QDAY));}
loadMonths();
</script></body></html>
"""


SESSIONIZE_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sessionize</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0}
header{padding:10px 16px;background:#1a1a1a;display:flex;gap:12px;align-items:center;border-bottom:1px solid #333;flex-wrap:wrap}
a{color:#9ccc9c}
select,button,input{background:#222;color:#eee;border:1px solid #444;border-radius:6px;padding:6px 10px;font-size:14px}
button{cursor:pointer}button:hover{background:#333}
button.primary{color:#b9e4b9;border-color:#4f8b4f;background:#183018;font-weight:700}
button:disabled{opacity:.4;cursor:wait}
#status{color:#aaa;font-size:12px}
#selinfo{color:#90caf9;font-size:12px}
/* Sessionizer strip block (GSD-309). These rules come from the Elyx CSS
   export of design/elyx/sessionize-strip.elyx (Actions run 50915969813,
   artifact elyx-sessionize-strip, copied to design/elyx/export/). Selectors
   follow the layer map in design/elyx/README.md; the export's per-frame
   (.frame01..10) and per-range (.rangeRow1..3) repeats collapse to one shared
   class each. Page-only lines (cursor, wrapping, hover/drop states, overflow
   ellipsis, font-family) stay as they were; the rest is the export verbatim. */
:root{
--ds-colors-page-bg:#111111;--ds-colors-strip-bg:#080808;--ds-colors-cell-bg:#000000;--ds-colors-thumb-bg:#151515;--ds-colors-badge-bg:rgba(0,0,0,.7);--ds-colors-text-primary:#eeeeee;--ds-colors-text-muted:#aaaaaa;--ds-colors-text-dim:#888888;--ds-colors-text-faint:#666666;--ds-colors-field-bg:#222222;--ds-colors-field-border:#444444;--ds-colors-divider-strip:#252525;--ds-colors-divider-row:#1c1c1c;--ds-colors-marker-cut:#ffcc80;--ds-colors-accent-selected:#42a5f5;--ds-colors-accent-anchor:#fff1a8;--ds-colors-gap-hover-bg:#1c1c1c;--ds-colors-gap-drop-bg:#2e4b2e;--ds-lengths-cell-width:118px;--ds-lengths-cell-height:96px;--ds-lengths-thumb-height:76px;--ds-lengths-gap-width:16px;--ds-lengths-marker-inset:6px;--ds-lengths-marker-width:5px;--ds-lengths-rank-width:110px;--ds-lengths-name-box-width:200px;
}
#strip-wrap,#strip-wrap *,#ranges,#ranges *{box-sizing:border-box}
.stripWrap{width:100%;display:flex;flex-direction:column;align-items:flex-start;background:var(--ds-colors-strip-bg, rgb(8 8 8 / 1));padding:12px 16px;flex-shrink:0}
#strip-wrap{border-bottom:1px solid var(--ds-colors-divider-strip)}
.stripRow{width:100%;display:flex;flex-direction:row;align-items:flex-start;gap:0px;flex-shrink:0}
#strip{flex-wrap:wrap}
.frame{width:var(--ds-lengths-cell-width, 118px);height:var(--ds-lengths-cell-height, 96px);display:flex;flex-direction:column;align-items:flex-start;background:var(--ds-colors-cell-bg, rgb(0 0 0 / 1));flex-shrink:0;cursor:pointer;position:relative}
.frame.anchor{border:2px solid var(--ds-colors-accent-anchor, rgb(255 241 168 / 1))}
.frame.selected{border:2px solid var(--ds-colors-accent-selected, rgb(66 165 245 / 1))}
.frame canvas,.frame img,.frame .noimg{width:100%;height:var(--ds-lengths-thumb-height, 76px);background:var(--ds-colors-thumb-bg, rgb(21 21 21 / 1));flex-shrink:0;position:relative;display:block;object-fit:cover}
.frame .noimg{color:var(--ds-colors-text-faint, rgb(102 102 102 / 1));white-space:pre;font-size:10px;line-height:1.2;font-family:ui-monospace,monospace;display:flex;align-items:center;justify-content:center;object-fit:initial}
.frame .fno{background:var(--ds-colors-badge-bg, rgb(0 0 0 / 0.7019608));padding:0px 3px;position:absolute;left:4px;top:2px;color:var(--ds-colors-text-primary, rgb(238 238 238 / 1));white-space:pre;font-size:10px;line-height:1.2;font-family:ui-monospace,monospace}
.frame .fdt{width:100%;display:flex;flex-direction:row;align-items:center;padding:2px 4px;flex-shrink:0;color:var(--ds-colors-text-muted, rgb(170 170 170 / 1));white-space:pre;font-size:10px;line-height:1.2;overflow:hidden;text-overflow:ellipsis;font-family:ui-monospace,monospace}
.gap{width:var(--ds-lengths-gap-width, 16px);height:var(--ds-lengths-cell-height, 96px);flex-shrink:0;position:relative;cursor:copy;flex:0 0 var(--ds-lengths-gap-width, 16px)}
.gap:hover{background:var(--ds-colors-gap-hover-bg)}
.marker{width:var(--ds-lengths-marker-width, 5px);height:var(--ds-lengths-cell-height, 96px);background:var(--ds-colors-marker-cut, rgb(255 204 128 / 1));border-radius:2px;position:absolute;left:var(--ds-lengths-marker-inset, 6px);top:0px;cursor:grab}
.gap.drop .marker,.gap.drop{background:var(--ds-colors-gap-drop-bg)}
.rangeList{width:100%;display:flex;flex-direction:column;align-items:flex-start;padding:12px 16px;flex-shrink:0}
#ranges{background:var(--ds-colors-page-bg)}
.range-row{width:100%;display:flex;flex-direction:row;align-items:center;gap:10px;padding:6px 0px;flex-shrink:0;flex-wrap:wrap;border-bottom:1px solid var(--ds-colors-divider-row);font-family:ui-monospace,monospace;font-size:12px;line-height:1.2}
.range-row .ranks{width:var(--ds-lengths-rank-width, 110px);color:var(--ds-colors-text-dim, rgb(136 136 136 / 1));white-space:pre-wrap;font-size:12px;line-height:1.2;flex-shrink:0;flex:0 0 var(--ds-lengths-rank-width, 110px)}
.range-row .rmeta{color:var(--ds-colors-text-muted, rgb(170 170 170 / 1));white-space:pre;font-size:12px;line-height:1.2;flex-shrink:0}
.range-row input{width:var(--ds-lengths-name-box-width, 200px);display:flex;flex-direction:row;align-items:center;background:var(--ds-colors-field-bg, rgb(34 34 34 / 1));border:1px solid var(--ds-colors-field-border, rgb(68 68 68 / 1));border-radius:6px;padding:6px 10px;flex-shrink:0;color:var(--ds-colors-text-primary, rgb(238 238 238 / 1));white-space:pre;font-size:13px;line-height:1.2;min-width:var(--ds-lengths-name-box-width, 200px);font-family:system-ui,sans-serif}
#job{color:#ffcc80;font-size:12px}
#help{font:11px ui-monospace,monospace;color:#777;padding:0 16px 12px}
</style></head><body>
<header>
<strong>sessionize</strong>
<a href="/">cull UI</a>
<a href="/today">on this day</a>
<a href="/strip">date strip</a>
<label>folder <input id="parent" size="52" placeholder="parent folder with RAFs"></label>
<button id="b-load">load</button>
<label>mode <select id="mode">
<option value="copied">copied (new shoot: copy + verify)</option>
<option value="referenced">referenced (backlog: keep files in place)</option>
</select></label>
<button id="b-confirm" class="primary" disabled>confirm — create sessions</button>
<span id="status"></span>
<span id="job"></span>
</header>
<header style="background:#141414;font-size:12px">
<span id="selinfo">click a photo, shift-click to select a range</span>
<button id="b-split-before">split before selection</button>
<button id="b-split-after">split after selection</button>
<button id="b-remove-marker">remove marker at selection start</button>
</header>
<div id="strip-wrap" class="stripWrap"><div id="strip" class="stripRow"></div></div>
<div id="ranges" class="rangeList"></div>
<div id="help">Click a photo to anchor, shift-click to select a range. Click a gap to add a split marker; click the orange marker or drag it to another gap. Rename each range below, then confirm.</div>
<script>
let PARENT='', FRAMES=[], CUTS=new Set([0]), NAMES={}, ANCHOR=null, SEL_START=0, SEL_END=0;
let MODE='copied', JOBKEY=null, POLL=null, DRAG_CUT=null;
const DEFAULT_NAMES=['alpha','bravo','charlie','delta','echo','foxtrot','golf','hotel','india','juliet','kilo','lima','mike','november','oscar','papa'];
function esc(v){return String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
async function api(u,o){const r=await fetch(u,o);if(!r.ok)throw new Error(await r.text());return r.json();}
function setStatus(t){document.getElementById('status').textContent=t;}
function setJob(t){document.getElementById('job').textContent=t;}
function defaultName(i){return i<DEFAULT_NAMES.length?DEFAULT_NAMES[i]:'range-'+(i+1);}
function cutList(){return [...CUTS].filter(c=>c>0&&c<FRAMES.length).concat([0]).sort((a,b)=>a-b);}
function ranges(){
  const cuts=cutList();const out=[];
  for(let i=0;i<cuts.length;i++){
    const start=cuts[i], end=(i+1<cuts.length?cuts[i+1]:FRAMES.length)-1;
    if(end<start)continue;
    out.push({start,end});
  }
  return out;
}
function ensureNames(){
  const starts=new Set(ranges().map(r=>r.start));
  const next={};
  let n=0;
  for(const s of [...starts].sort((a,b)=>a-b)){
    next[s]=NAMES[s]||defaultName(n);n++;
  }
  NAMES=next;
}
function thumbUrl(f){return '/api/sessionize/thumb?path='+encodeURIComponent(PARENT)+'&rel='+encodeURIComponent(f.relative_path);}
function renderStrip(){
  const box=document.getElementById('strip');
  const cells=[];
  FRAMES.forEach((f,i)=>{
    const sel=(i>=SEL_START&&i<=SEL_END&&ANCHOR!==null)?' selected':'';
    const anc=(ANCHOR===i)?' anchor':'';
    cells.push(`<div class="frame${sel}${anc}" data-n="${i}" title="${esc(f.relative_path)} · ${esc(f.dt)}">
      <span class="fno">${i+1}</span>
      <img src="${thumbUrl(f)}" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'noimg',textContent:'no preview'}))">
      <div class="fdt">${esc(f.dt.replace('T',' '))}</div>
    </div>`);
    if(i<FRAMES.length-1){
      const cut=CUTS.has(i+1);
      cells.push(`<div class="gap${cut?' cut':''}" data-gap="${i+1}">${cut?'<span class="marker" draggable="true" title="drag or click to remove this split"></span>':''}</div>`);
    }
  });
  box.innerHTML=cells.join('');
  box.querySelectorAll('.frame').forEach(el=>{
    el.onclick=e=>{
      const n=+el.dataset.n;
      if(e.shiftKey&&ANCHOR!==null){SEL_START=Math.min(ANCHOR,n);SEL_END=Math.max(ANCHOR,n);}
      else{ANCHOR=n;SEL_START=n;SEL_END=n;}
      render();
    };
  });
  box.querySelectorAll('.gap').forEach(el=>{
    const gap=+el.dataset.gap;
    el.onclick=e=>{
      if(e.target.classList.contains('marker'))return;
      if(CUTS.has(gap))CUTS.delete(gap);else CUTS.add(gap);
      ensureNames();render();
    };
    el.ondragover=e=>{e.preventDefault();el.classList.add('drop');};
    el.ondragleave=()=>el.classList.remove('drop');
    el.ondrop=e=>{
      e.preventDefault();el.classList.remove('drop');
      if(DRAG_CUT!==null&&DRAG_CUT!==gap){CUTS.delete(DRAG_CUT);CUTS.add(gap);ensureNames();render();}
      DRAG_CUT=null;
    };
    const marker=el.querySelector('.marker');
    if(marker){
      marker.ondragstart=e=>{DRAG_CUT=gap;e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',String(gap));};
      marker.onclick=e=>{e.stopPropagation();CUTS.delete(gap);ensureNames();render();};
    }
  });
}
function renderRanges(){
  const box=document.getElementById('ranges');
  const rs=ranges();
  box.innerHTML=rs.map((r,idx)=>{
    const first=FRAMES[r.start], last=FRAMES[r.end];
    const span=first.dt.slice(0,10)===last.dt.slice(0,10)
      ? first.dt.replace('T',' ')+' → '+last.dt.slice(11,16)
      : first.dt.replace('T',' ')+' → '+last.dt.replace('T',' ');
    return `<div class="range-row">
      <span class="ranks">#${idx+1} frames ${r.start+1}–${r.end+1}</span>
      <input class="range-name" data-start="${r.start}" value="${esc(NAMES[r.start]||'')}" aria-label="name for range ${idx+1}">
      <span class="rmeta">${r.end-r.start+1} photos · ${esc(span)}</span>
    </div>`;
  }).join('')||'<div class="rmeta" style="color:#777">load a folder to see proposed ranges</div>';
  box.querySelectorAll('.range-name').forEach(inp=>{
    inp.oninput=()=>{NAMES[+inp.dataset.start]=inp.value;};
  });
}
function render(){
  ensureNames();renderStrip();renderRanges();
  const n=FRAMES.length;
  document.getElementById('b-confirm').disabled=!n;
  document.getElementById('status').textContent=n?`${n} photos · ${ranges().length} ranges`:'';
  document.getElementById('selinfo').textContent=ANCHOR===null?'click a photo, shift-click to select a range':
    (SEL_START===SEL_END?`selected photo ${SEL_START+1}`:`selected photos ${SEL_START+1}–${SEL_END+1}`);
}
async function load(){
  const path=document.getElementById('parent').value.trim();
  if(!path){setStatus('enter a parent folder');return;}
  setStatus('reading…');
  try{
    const d=await api('/api/sessionize?path='+encodeURIComponent(path));
    PARENT=d.path;FRAMES=d.frames;ANCHOR=null;SEL_START=0;SEL_END=0;
    CUTS=new Set([0,FRAMES.length]);NAMES={};
    (d.proposed||[]).forEach(p=>{CUTS.add(p.start);NAMES[p.start]=p.name;});
    render();
  }catch(e){setStatus('load failed: '+e.message);}
}
document.getElementById('b-load').onclick=load;
document.getElementById('b-split-before').onclick=()=>{if(ANCHOR===null||SEL_START===0)return;CUTS.add(SEL_START);ensureNames();render();};
document.getElementById('b-split-after').onclick=()=>{if(ANCHOR===null||SEL_END+1>=FRAMES.length)return;CUTS.add(SEL_END+1);ensureNames();render();};
document.getElementById('b-remove-marker').onclick=()=>{if(ANCHOR===null||SEL_START===0)return;CUTS.delete(SEL_START);ensureNames();render();};
document.getElementById('b-confirm').onclick=async()=>{
  const rs=ranges().map(r=>({start:r.start,end:r.end,name:(NAMES[r.start]||'').trim()}));
  const missing=rs.filter(r=>!r.name);
  if(missing.length){setJob('every range needs a name');return;}
  const mode=document.getElementById('mode').value;
  document.getElementById('b-confirm').disabled=true;
  try{
    const d=await api('/api/sessionize',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:PARENT,mode,ranges:rs})});
    JOBKEY=d.job;setJob('creating '+rs.length+' sessions…');poll();
  }catch(e){setJob('failed: '+e.message);document.getElementById('b-confirm').disabled=false;}
};
async function poll(){
  if(POLL)clearTimeout(POLL);
  try{
    const j=await api('/api/job?path='+encodeURIComponent(JOBKEY));
    if(j.state==='running'){
      const pct=(Number.isFinite(j.total)&&j.total)?` ${j.progress||0}/${j.total}`:'';
      setJob((j.log||'working')+pct);POLL=setTimeout(poll,500);return;
    }
    if(j.state==='error'){setJob('failed: '+(j.error||'unknown'));document.getElementById('b-confirm').disabled=false;return;}
    if(j.state==='done'){
      const made=(j.sessions||[]).map(s=>s.name+' ('+s.count+')').join(', ');
      setJob('created: '+made);document.getElementById('b-confirm').disabled=false;return;
    }
    POLL=setTimeout(poll,500);
  }catch(e){setJob('poll failed: '+e.message);document.getElementById('b-confirm').disabled=false;}
}
const qp=new URLSearchParams(location.search);
if(qp.get('path')){document.getElementById('parent').value=qp.get('path');load();}
</script></body></html>
"""


def _sessions(cfg: UserConfig) -> list[dict]:
    root = cfg.archive_path()
    out = []
    if not root.is_dir():
        return out
    for yml in sorted(root.rglob(SESSION_FILENAME)):
        try:
            s = load_session(yml.parent)
        except Exception:
            continue
        st = build_status(s)
        out.append(
            {
                "name": s.name,
                "date": s.date,
                "path": str(s.root()),
                "raw": st["counts"].get("raw", 0),
            }
        )
    return sorted(out, key=lambda d: (d["date"], d["name"]))


def _resolve_session(cfg: UserConfig, raw: str) -> Session:
    p = Path(raw).expanduser().resolve()
    # constrain to archive root to avoid path traversal serving arbitrary files
    try:
        p.relative_to(cfg.archive_path())
    except ValueError:
        raise PermissionError(f"session outside archive: {p}")
    return load_session(p)


def _create_shoot(cfg: UserConfig, source: Session, name: str,
                  stems: list[str]) -> Session:
    """Create an independent session backed by links to selected source files."""
    from datetime import date
    from .session import _slugify

    slug = _slugify(name)
    wanted = set(stems)
    raws = {p.stem: p for p in source.list_raws()}
    chosen = [p for stem, p in raws.items() if stem in wanted]
    if not chosen or len(chosen) != len(wanted):
        missing = sorted(wanted - set(raws))
        raise ValueError(f"selected photos do not match source RAWs: {', '.join(missing)}")
    shoot_date = date.fromisoformat(source.date)
    root = make_session_dir(cfg.archive_path(), shoot_date, slug)
    if (root / SESSION_FILENAME).exists() or any(root.iterdir()):
        raise FileExistsError(f"shoot already exists: {root}")
    shoot = Session(name=slug, date=source.date, path=str(root), camera=source.camera,
                    stock=source.stock, color_stock=source.color_stock,
                    source=f"split from {source.root()}")
    shoot.ensure_dirs()
    for raw in chosen:
        (shoot.raw_dir() / raw.name).symlink_to(raw)
        proof = source.proof_neutral_dir() / f"{raw.stem}.jpg"
        if not proof.exists():
            proof = source.proof_neutral_dir() / f"{raw.stem}.JPG"
        if proof.exists():
            shutil.copy2(proof, shoot.proof_neutral_dir() / proof.name)
    shoot.stages.imported = True
    shoot.stages.proofed = len(list(shoot.proof_neutral_dir().iterdir())) == len(chosen)
    shoot.counts = {"imported_copied": len(chosen), "imported_skipped": 0}
    save_session(shoot)
    return shoot


def _match_any(stem: str, marks: set[str]) -> bool:
    return any(s == stem or stem.endswith(s) for s in marks)


# --- UTC offset (for the per-frame time marker) ---------------------------
# EXIF supports OffsetTimeOriginal (+HH:MM), but Fujifilm bodies do not
# write it, so it is normally absent. When absent, infer the zone from
# GPS coordinates (EXIF GPS, per-frame GPS, else session GPS) and take
# the DST-correct offset for the capture datetime. Frames with no
# coordinates anywhere in the session fall back to the nearest located
# frame in the session, then to this machine's local timezone, so every
# frame shows an offset. Real location data always wins over fallback.
_tzfinder = None
_tzfinder_tried = False
_tzfinder_lock = threading.Lock()
_tz_zone_cache: dict[tuple[float, float], str | None] = {}


def _format_offset(delta) -> str:
    total = int(delta.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def _valid_offset(text: str) -> str:
    import re as _re
    return text if _re.fullmatch(r"[+-]\d{2}:\d{2}", text or "") else ""


def _parse_coords(text: str):
    import re as _re
    m = _re.search(r"(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)", text or "")
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _zone_at(lat: float, lon: float) -> str | None:
    global _tzfinder, _tzfinder_tried
    key = (round(lat, 3), round(lon, 3))
    if key in _tz_zone_cache:
        return _tz_zone_cache[key]
    with _tzfinder_lock:
        if key in _tz_zone_cache:
            return _tz_zone_cache[key]
        if not _tzfinder_tried:
            _tzfinder_tried = True
            try:
                from timezonefinder import TimezoneFinder
                _tzfinder = TimezoneFinder()
            except Exception:
                _tzfinder = None
        zone = None
        if _tzfinder is not None:
            try:
                zone = _tzfinder.timezone_at(lat=lat, lng=lon)
            except Exception:
                zone = None
        _tz_zone_cache[key] = zone
        return zone


def _infer_offset(coords_text: str, naive_dt) -> str:
    coords = _parse_coords(coords_text)
    if coords is None or naive_dt is None:
        return ""
    zone = _zone_at(*coords)
    if not zone:
        return ""
    try:
        from zoneinfo import ZoneInfo
        return _format_offset(naive_dt.replace(tzinfo=ZoneInfo(zone)).utcoffset())
    except Exception:
        return ""


def _nearest_coords(candidates, naive_dt):
    """candidates: list[(datetime, coords_text)]. Pick the coords whose
    capture time is closest to naive_dt (first candidate if naive_dt is
    None). Returns "" when there are no candidates."""
    if not candidates:
        return ""
    if naive_dt is None:
        return candidates[0][1]
    return min(candidates, key=lambda c: abs((c[0] - naive_dt).total_seconds()))[1]


_local_zone_key = False  # False=untried, None=unavailable, str=IANA key


def _local_offset(naive_dt) -> str:
    """Offset of this machine's timezone (/etc/localtime) at naive_dt.
    Last-resort inference for frames with no location data anywhere."""
    global _local_zone_key
    if naive_dt is None:
        return ""
    if _local_zone_key is False:
        _local_zone_key = None
        try:
            resolved = str(Path("/etc/localtime").resolve())
            marker = "zoneinfo/"
            if marker in resolved:
                _local_zone_key = resolved.split(marker, 1)[1]
        except Exception:
            pass
    if not _local_zone_key:
        return ""
    try:
        from zoneinfo import ZoneInfo
        return _format_offset(
            naive_dt.replace(tzinfo=ZoneInfo(_local_zone_key)).utcoffset())
    except Exception:
        return ""


# exif cache: (session path, view) -> (dir fingerprint, {filename: {dt, gps}})
_exif_cache: dict[tuple[str, str], tuple[tuple, dict[str, dict[str, str]]]] = {}
_exif_lock = threading.Lock()


def _exif_for_view(cfg: UserConfig, session: Session, view: str,
                   files: list[Path], variant: str | None = None) -> dict[str, dict[str, str]]:
    """One batched exiftool spawn for every visible file. Cached on dir mtime.

    Returns {filename: {"dt": "2025-11-28 17:45:03", "gps": "48.8566, 2.3522",
    "offset": "-05:00"}}. Missing tags -> "". Never raises (degrades to empty).
    """
    import json as _json
    import shutil as _shutil
    import subprocess as _sp

    key = (str(session.root()), f"{view}:{variant or VARIANT_MONO}")
    try:
        # ExifTool -P preserves mtime; ctime catches metadata-only rewrites.
        fp = tuple(sorted(
            (p.name, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
            for p in files for st in [p.stat()]
        ))
    except OSError:
        return {}
    with _exif_lock:
        hit = _exif_cache.get(key)
        if hit and hit[0] == fp:
            return hit[1]
    et = cfg.tools.get("exiftool") or _shutil.which("exiftool")
    data: dict[str, dict[str, str]] = {}
    if et and files:
        try:
            proc = _sp.run(
                [et, "-j", "-fast", "-n", "-d", "%Y-%m-%d %H:%M:%S",
                 "-DateTimeOriginal", "-OffsetTimeOriginal", "-OffsetTimeDigitized",
                 "-GPSLatitude", "-GPSLongitude",
                 *(str(p) for p in files)],
                capture_output=True, text=True, check=False, timeout=60,
            )
            arr = _json.loads(proc.stdout or "[]")
        except Exception:
            arr = []
        for entry in arr:
            try:
                name = Path(str(entry.get("SourceFile", ""))).name
                dt = str(entry.get("DateTimeOriginal", "") or "")
                if len(dt) >= 10 and dt[4] == ":" and dt[7] == ":":
                    dt = f"{dt[:4]}-{dt[5:7]}-{dt[8:]}"
                lat, lon = entry.get("GPSLatitude"), entry.get("GPSLongitude")
                gps = ""
                if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                    gps = f"{lat:.4f}, {lon:.4f}"
                offset = _valid_offset(str(
                    entry.get("OffsetTimeOriginal")
                    or entry.get("OffsetTimeDigitized") or ""))
                data[name] = {"dt": dt, "gps": gps, "offset": offset}
            except Exception:
                continue
    with _exif_lock:
        _exif_cache[key] = (fp, data)
    return data


def _items(
    cfg: UserConfig,
    session: Session,
    view: str = "proofs",
    filter_state: str = "all",
    variant: str | None = None,
) -> list[dict]:
    d = _view_dir(session, view, variant)
    proofs = list_jpegs(d)
    stems = session.select_stems()
    kept = set(stems) if stems is not None else set()
    rejected = session.reject_stems()
    exif = _exif_for_view(cfg, session, view, proofs, variant=variant)
    items = []
    parsed_dts: list = []
    own_coords: list[str] = []
    for proof in proofs:
        stem = proof.stem
        # graded/export files carry _print/_web suffixes; strip to raw stem
        base = _frame_stem(stem)
        state = ""
        if _match_any(base, rejected) or _match_any(stem, rejected):
            state = "reject"
        elif stems is not None and (_match_any(base, kept) or _match_any(stem, kept)):
            state = "keep"
        if filter_state == "kept" and state != "keep":
            continue
        if filter_state == "not-rejected" and state == "reject":
            continue
        if filter_state == "unflagged" and state != "":
            continue
        tag = exif.get(proof.name, {})
        frame_gps = session.frame_gps.get(base)
        naive = None
        if tag.get("dt"):
            from datetime import datetime as _dt
            try:
                naive = _dt.strptime(tag["dt"], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                naive = None
        coords = tag.get("gps") or frame_gps or ""
        offset = tag.get("offset", "") or _infer_offset(
            coords or session.gps or "", naive)
        items.append({"stem": base, "file": proof.name, "state": state,
                      "kept": state == "keep",
                      "dt": tag.get("dt", ""), "gps": tag.get("gps", ""),
                      "offset": offset,
                      "frame_gps": frame_gps,
                      "has_frame_gps": bool(frame_gps)})
        parsed_dts.append(naive)
        own_coords.append(coords)
    # Frames still missing an offset: infer from the nearest located
    # frame in this session, else this machine's local timezone.
    candidates = [(dt, c) for dt, c in zip(parsed_dts, own_coords)
                  if c and dt is not None]
    for item, naive in zip(items, parsed_dts):
        if item["offset"]:
            continue
        item["offset"] = _infer_offset(_nearest_coords(candidates, naive), naive) \
            or _local_offset(naive)
    return items


def _set_mark(session: Session, stem: str, mark: str) -> None:
    """Tri-state mark: keep -> selects/, reject -> rejects/, clear -> neither."""
    stem = Path(stem).stem
    if not stem:
        raise ValueError("missing stem")
    sel, rej = session.selects_dir(), session.rejects_dir()
    sel.mkdir(parents=True, exist_ok=True)
    rej.mkdir(parents=True, exist_ok=True)
    for d in (sel, rej):
        for p in d.iterdir():
            if p.is_file() and Path(p.name).stem == stem:
                p.unlink()
    if mark == "keep":
        (sel / stem).touch(exist_ok=True)
    elif mark == "reject":
        (rej / stem).touch(exist_ok=True)
    elif mark == "clear":
        pass
    else:
        raise ValueError(f"bad mark {mark!r}; want keep|reject|clear")
    save_session(session)


def _allowed_source(path: Path) -> Path:
    """Resolve + constrain import sources to known roots (no arbitrary FS reads)."""
    p = path.expanduser().resolve()
    roots = [
        Path.home() / "Pictures",
        Path("/run/media"),
        Path("/mnt"),
        Path("/tmp"),
        Path("/Volumes"),
    ]
    if not p.is_dir():
        raise NotADirectoryError(f"import source is not a directory: {p}")
    for r in roots:
        try:
            p.relative_to(r.resolve() if r.exists() else r)
            return p
        except ValueError:
            continue
    raise PermissionError(
        f"source outside allowed roots (~/Pictures, /run/media, /mnt, /tmp, /Volumes): {p}"
    )


def _detect_cards() -> list[dict]:
    """Find mounted removable folders containing RAFs, without reading EXIF."""
    from .import_card import list_source_rafs

    root = Path("/run/media") / Path.home().name
    if not root.is_dir():
        return []
    cards = []
    for path in sorted(root.iterdir()):
        if not path.is_dir():
            continue
        try:
            count = len(list_source_rafs(path))
        except OSError:
            continue
        if count:
            cards.append({"name": path.name, "path": str(path), "count": count})
    return cards


def _do_import_job(
    cfg: UserConfig,
    job_key: str,
    source: str,
    correct_dt: str | None,
    gps: str | None,
    name: str | None,
) -> None:
    """Copy one automatic daily inbox, then generate proofs separately."""
    from datetime import date as _date

    from .import_card import import_photos

    t0 = time.time()
    try:
        inbox_name = (name or "").strip() or "card-inbox"

        def _prog(done: int, total: int, _fn: str = "") -> None:
            with _jobs_lock:
                _jobs[job_key] = {
                    "state": "running", "op": "import",
                    "log": f"copying {done}/{total} RAFs",
                    "progress": done, "total": total,
                    "error": "", "updated": time.time(),
                }

        session = import_photos(
            cfg,
            Path(source),
            name=inbox_name,
            shoot_date=_date.today(),
            correct_dt=(correct_dt or None),
            prompt=False,
            gps=(gps or None),
            progress=_prog,
        )
        session_path = str(session.root())
        copied = int(session.counts.get("imported_copied", 0))
        skipped = int(session.counts.get("imported_skipped", 0))
        dt = time.time() - t0
        with _jobs_lock:
            # The source job stays complete while the session job tracks proofs.
            _jobs[session_path] = {
                "state": "running", "op": "proof", "log": "generating proofs",
                "progress": 0, "total": 1,
                "error": "", "updated": time.time(),
            }
            _jobs[job_key] = {
                "state": "done",
                "op": "import",
                "log": f"{copied} copied · {skipped} skipped · verified ({dt:.0f}s) — card can be unmounted",
                "session": session_path,
                "progress": 1, "total": 1,
                "error": "",
                "updated": time.time(),
            }
        threading.Thread(
            target=_do_job,
            args=(cfg, session_path, "proof", {}),
            daemon=True,
        ).start()
    except Exception as e:  # noqa: BLE001 — surfaced to UI poll
        with _jobs_lock:
            _jobs[job_key] = {
                "state": "error",
                "op": "import",
                "log": "",
                "progress": 0, "total": 1,
                "error": str(e),
                "updated": time.time(),
            }


def _do_sessionize_job(
    cfg: UserConfig,
    job_key: str,
    parent: str,
    mode: str,
    ranges: object,
) -> None:
    """Background worker: create every confirmed range as a session."""
    from . import sessionize

    t0 = time.time()
    try:
        def _prog(done: int, total: int, message: str) -> None:
            with _jobs_lock:
                _jobs[job_key] = {
                    "state": "running", "op": "sessionize",
                    "log": message, "progress": done, "total": total,
                    "error": "", "updated": time.time(),
                }

        sessions = sessionize.create_sessions(
            cfg, Path(parent), ranges if isinstance(ranges, list) else [],
            mode=mode, progress=_prog,
        )
        dt = time.time() - t0
        with _jobs_lock:
            _jobs[job_key] = {
                "state": "done",
                "op": "sessionize",
                "log": f"{len(sessions)} sessions created ({dt:.0f}s)",
                "sessions": [
                    {
                        "name": s.name,
                        "path": s.path,
                        "date": s.date,
                        "count": int(s.counts.get("raw", 0)),
                        "source_mode": s.source_mode,
                    }
                    for s in sessions
                ],
                "progress": len(sessions), "total": len(sessions),
                "error": "", "updated": time.time(),
            }
    except Exception as e:  # noqa: BLE001 — surfaced to UI poll
        with _jobs_lock:
            _jobs[job_key] = {
                "state": "error",
                "op": "sessionize",
                "log": "",
                "progress": 0, "total": 1,
                "error": str(e),
                "updated": time.time(),
            }


def _do_job(cfg: UserConfig, path: str, op: str, extra: dict) -> None:
    """Background worker: run one pipeline op, record outcome in _jobs."""
    from .export import run_export
    from .grade import run_grade, run_preview
    from .meta import run_meta
    from .proof import run_proof

    t0 = time.time()
    try:
        s = load_session(path)
        report = lambda done, total, label: _report_job_progress(
            path, done, total, f"{label} {done}/{total}"
        )
        if op == "proof":
            s = run_proof(cfg, s, progress_cb=report)
            log = f"proofs={s.counts.get('proof_neutral')}"
        elif op == "grade":
            stems = extra.get("stems") or []
            if isinstance(stems, str):
                stems = [stems]
            s = run_grade(
                cfg, s, stock=extra.get("stock"), stems=list(stems) or None,
                color_stock=extra.get("color_stock"),
                progress_cb=report,
            )
            if stems:
                log = f"graded={s.counts.get('last_graded')} selected total={s.counts.get('graded')}"
            else:
                log = f"graded={s.counts.get('graded')}/{s.counts.get('grade_targets')}"
        elif op == "preview":
            stems = extra.get("stems") or []
            if isinstance(stems, str):
                stems = [stems]
            outs = run_preview(cfg, s, list(stems), stock=extra.get("stock"),
                               progress_cb=report)
            log = f"preview={','.join(outs)}"
        elif op == "clear-tags":
            strip_gps = s.strip_gps
            s.strip_gps = False
            s = run_meta(cfg, s, clear_keywords=True, gps_stems=[])
            s.strip_gps = strip_gps
            save_session(s)
            log = f"cleared keyword tags from {s.counts.get('meta_tagged')} JPEGs"
        elif op == "meta":
            kws = [k.strip() for k in str(extra.get("keywords", "")).split(",") if k.strip()]
            gps_in = (extra.get("gps") or "").strip() or None
            shift_in = (extra.get("time_shift") or "").strip() or None
            gps_stems = extra.get("gps_stems")
            stems = extra.get("stems")
            if isinstance(gps_stems, str):
                gps_stems = [gps_stems]
            if isinstance(stems, str):
                stems = [stems]
            s = run_meta(cfg, s, keywords=kws, gps=gps_in, time_shift=shift_in,
                         gps_stems=list(gps_stems) if gps_stems is not None else None,
                         stems=list(stems) if stems is not None else None)
            log = f"tagged={s.counts.get('meta_tagged')} gps={s.gps} shift={s.time_shift} keywords={s.keywords}"
        elif op == "export":
            s = run_export(cfg, s, strip=extra.get("strip"), progress_cb=report)
            log = f"print={s.counts.get('export_print')} web={s.counts.get('export_web')}"
        else:
            raise ValueError(f"unknown op {op!r}")
        dt = time.time() - t0
        with _jobs_lock:
            _jobs[path] = {"state": "done", "op": op, "log": f"{log} ({dt:.0f}s)",
                           "progress": 1, "total": 1,
                           "error": "", "updated": time.time()}
    except Exception as e:  # noqa: BLE001 — surfaced to UI poll
        with _jobs_lock:
            _jobs[path] = {"state": "error", "op": op, "log": "",
                           "error": str(e), "updated": time.time()}


def make_server(cfg: UserConfig, port: int = 8000) -> ThreadingHTTPServer:
    """Build the local HTTP server (separated from serve_forever for tests)."""
    # Upgrade an older catalog before serving (GSD-320): the cull views need
    # schema version 4, and an old file would otherwise fail every query.
    catalog_start_error: str | None = None
    catalog_path = Path(cfg.catalog_path).expanduser()
    if catalog_path.is_file():
        try:
            init_catalog(catalog_path)
        except CatalogSchemaError as exc:
            catalog_start_error = f"catalog cannot be used: {exc}"

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(
            self,
            body: bytes,
            ctype: str = "application/json",
            headers: dict[str, str] | None = None,
            status: int = 200,
        ):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _catalog_blocked(self, path: str) -> bool:
            if catalog_start_error is None or not path.startswith("/api/"):
                return False
            self._send(
                json.dumps({"ok": False, "error": catalog_start_error}).encode(),
                status=500,
            )
            return True

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if self._catalog_blocked(u.path):
                return
            if u.path in ("/", "/index.html"):
                self._send(PAGE.encode(), "text/html; charset=utf-8")
            elif u.path == "/today":
                # On This Day is now a mode inside the cull page (GSD-320).
                forward: dict[str, str] = {"mode": "onthisday"}
                md = q.get("month_day", [""])[0] or q.get("day", [""])[0]
                if md:
                    forward["month_day"] = md
                self.send_response(302)
                self.send_header("Location", "/?" + urllib.parse.urlencode(forward))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif u.path == "/strip":
                self._send(STRIP_PAGE.encode(), "text/html; charset=utf-8")
            elif u.path == "/sessionize":
                self._send(SESSIONIZE_PAGE.encode(), "text/html; charset=utf-8")
            elif u.path == FONT_ROUTE:
                # GSD-328: filmstrip edge-print font. A missing file is a 404 and
                # the page's font stack falls back to system sans.
                if not FONT_FILE.is_file():
                    self.send_error(404, "font file not found")
                    return
                self._send(
                    FONT_FILE.read_bytes(),
                    "font/ttf",
                    {"Cache-Control": "public, max-age=86400"},
                )
            elif u.path == "/api/sessionize":
                try:
                    from . import sessionize

                    parent = _allowed_source(Path(q.get("path", [""])[0]))
                    frames = sessionize.list_frames(cfg, parent)
                    gap_minutes = sessionize.resolve_gap_minutes(
                        cfg, q.get("gap_minutes", [None])[0]
                    )
                    payload = {
                        "path": str(parent),
                        "count": len(frames),
                        "frames": frames,
                        "proposed": sessionize.proposed_ranges(
                            frames, gap_hours=gap_minutes / 60.0
                        ),
                        "proposals": sessionize.split_proposals(frames, gap_minutes),
                        "gaps": sessionize.time_gaps(frames, gap_minutes),
                        "modes": list(sessionize.SOURCE_MODES),
                        "gap_hours": gap_minutes / 60.0,
                        "gap_minutes": gap_minutes,
                    }
                except (OSError, RuntimeError, ValueError) as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/sessionize/frames":
                try:
                    from . import sessionize

                    parent = _allowed_source(Path(q.get("path", [""])[0]))
                    gap_minutes = sessionize.resolve_gap_minutes(
                        cfg, q.get("gap_minutes", [None])[0]
                    )
                    payload = sessionize.sessionize_frames(
                        cfg,
                        parent,
                        gap_minutes=gap_minutes,
                        previews=q.get("previews", ["1"])[0] not in ("0", "false", "no"),
                    )
                except (OSError, RuntimeError, ValueError) as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/sessionize/thumb":
                try:
                    from . import sessionize

                    parent = _allowed_source(Path(q.get("path", [""])[0]))
                    rel = q.get("rel", [""])[0]
                    thumb = sessionize.thumb_for(cfg, parent, rel) if rel else None
                except (OSError, RuntimeError, ValueError):
                    thumb = None
                if thumb is None or not thumb.is_file():
                    self.send_error(404, "no preview for that frame")
                    return
                self._send(thumb.read_bytes(), "image/jpeg")
            elif u.path == "/api/thumb":
                # Catalog-row thumbnail (GSD-320).  The row is looked up by
                # (source, relative path); no raw filesystem path is accepted.
                source = q.get("source", [""])[0]
                rel = q.get("path", [""])[0]
                if not source or not rel:
                    self.send_error(400, "source and path are required")
                    return
                edge = 320
                raw_edge = q.get("edge", [""])[0]
                large = q.get("large", ["0"])[0].lower() in ("1", "true", "yes")
                if raw_edge:
                    try:
                        edge = int(raw_edge)
                    except ValueError:
                        self.send_error(400, "edge must be an integer")
                        return
                elif large:
                    edge = 1024
                try:
                    from . import thumbs

                    result = thumbs.thumb_for(cfg, source, rel, edge=edge)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                cache_ctl = "no-store" if result["placeholder"] else "public, max-age=86400"
                self._send(
                    result["body"],
                    result["content_type"],
                    {"Cache-Control": cache_ctl},
                )
            elif u.path == "/api/library":
                # Catalog-backed library cull view (GSD-320): filters, header
                # counts by cull state, one page of 60 rows at a time.
                from . import thumbs

                try:
                    page = int(q.get("page", ["1"])[0] or 1)
                    page_size = int(q.get("page_size", ["60"])[0] or 60)
                    payload = catalog_library(
                        cfg.catalog_path,
                        source=q.get("source", [""])[0] or None,
                        month=q.get("month", [""])[0] or None,
                        month_day=q.get("month_day", [""])[0] or None,
                        filename=q.get("filename", [""])[0] or None,
                        frame_class=q.get("frame_class", [""])[0] or None,
                        state=q.get("state", ["all"])[0] or "all",
                        page=page,
                        page_size=page_size,
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                for frame in payload.get("frames", []):
                    frame["thumb"] = thumbs.thumb_url(
                        frame["source"], frame["relative_path"]
                    )
                    frame["thumb_large"] = thumbs.thumb_url(
                        frame["source"],
                        frame["relative_path"],
                        edge=thumbs.LARGE_EDGE,
                    )
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/cards":
                self._send(json.dumps(_detect_cards()).encode())
            elif u.path == "/api/months":
                src = q.get("source", [""])[0] or None
                try:
                    payload = catalog_months_by_date(cfg.catalog_path, source=src)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/on-this-day":
                md = (
                    q.get("month_day", [""])[0]
                    or q.get("day", [""])[0]
                    or default_month_day()
                )
                src = q.get("source", [""])[0] or None
                try:
                    payload = build_on_this_day_home(
                        cfg.catalog_path,
                        month_day=md,
                        source=src,
                        archive_root=cfg.archive_path(),
                        proxy_root=cfg.proxy_root,
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/preview":
                src = q.get("source", [""])[0]
                rel = q.get("path", [""])[0]
                if not src or not rel:
                    self.send_error(400, "source and path are required")
                    return
                f = resolve_preview_file(
                    cfg.catalog_path,
                    source=src,
                    relative_path=rel,
                    archive_root=cfg.archive_path(),
                    proxy_root=cfg.proxy_root,
                )
                if f is None or not f.is_file():
                    self.send_error(404, "no local preview for that frame")
                    return
                ctype = mimetypes.guess_type(str(f))[0] or "image/jpeg"
                self._send(f.read_bytes(), ctype)
            elif u.path == "/api/strip":
                day = q.get("day", [""])[0] or None
                month = q.get("month", [""])[0] or None
                src = q.get("source", [""])[0] or None
                try:
                    limit = int(q.get("limit", ["48"])[0])
                except ValueError:
                    self.send_error(400, "limit must be an integer")
                    return
                try:
                    payload = neighbor_strip(
                        cfg.catalog_path,
                        day=day,
                        month=month,
                        source=src,
                        limit=limit,
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                from . import thumbs

                for day in payload.get("days", []):
                    for frame in day.get("frames", []):
                        frame["thumb"] = thumbs.thumb_url(
                            frame["source"], frame["relative_path"]
                        )
                        frame["thumb_large"] = thumbs.thumb_url(
                            frame["source"],
                            frame["relative_path"],
                            edge=thumbs.LARGE_EDGE,
                        )
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/geocode":
                global _geocode_last_request
                query = q.get("q", [""])[0].strip()
                if len(query) < 3:
                    self.send_error(400, "search query must be at least 3 characters")
                    return
                cache_key = query.casefold()
                with _geocode_lock:
                    matches = _geocode_cache.get(cache_key)
                    if matches is None:
                        wait = 1.0 - (time.monotonic() - _geocode_last_request)
                        if wait > 0:
                            time.sleep(wait)
                        _geocode_last_request = time.monotonic()
                        base = os.environ.get(
                            "DOMESTIC_SOUL_SNIPER_GEOCODER_URL",
                            "https://nominatim.openstreetmap.org/search",
                        )
                        url = base + "?" + urllib.parse.urlencode({
                            "q": query, "format": "jsonv2", "limit": 5,
                        })
                        request = urllib.request.Request(url, headers={
                            "User-Agent": "domestic-soul-sniper/0.1 (local photo contact sheet address search)",
                        })
                        try:
                            with urllib.request.urlopen(request, timeout=12) as response:
                                payload = json.loads(response.read())
                        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                            self.send_error(502, f"address search unavailable: {e}")
                            return
                        matches = [{
                            "name": str(place.get("display_name") or query),
                            "lat": float(place["lat"]),
                            "lon": float(place["lon"]),
                        } for place in payload if "lat" in place and "lon" in place]
                        _geocode_cache[cache_key] = matches
                self._send(json.dumps(matches).encode())
            elif u.path == "/api/sessions":
                self._send(json.dumps(_sessions(cfg)).encode())
            elif u.path == "/api/session":
                try:
                    s = _resolve_session(cfg, q.get("path", [""])[0])
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                view = q.get("view", ["proofs"])[0]
                filter_state = q.get("filter", ["all"])[0]
                if filter_state not in ("all", "kept", "not-rejected", "unflagged"):
                    filter_state = "all"
                variant = q.get("variant", [VARIANT_MONO])[0]
                if variant not in ("mono", "color"):
                    variant = VARIANT_MONO
                st = build_status(s)
                views = {
                    v: (
                        sum(len(list_jpegs(d)) for d in s.variant_dirs(v).values())
                        if v in OUTPUT_KINDS
                        else len(list_jpegs(_view_dir(s, v)))
                    )
                    for v in ("proofs", "graded", "print", "web")
                }
                self._send(json.dumps({
                    "items": _items(cfg, s, view, filter_state=filter_state, variant=variant),
                    "stages": st["stages"],
                    "counts": st["counts"],
                    "stock": s.stock,
                    "color_stock": s.color_stock,
                    "dual": s.dual_variant(),
                    "variant": variant,
                    "keywords": s.keywords,
                    "frame_keywords": s.frame_keywords,
                    "frame_gps": s.frame_gps,
                    "gps": s.gps,
                    "strip_gps": s.strip_gps,
                    "time_shift": s.time_shift,
                    "views": views,
                }).encode())
            elif u.path == "/api/rejected":
                try:
                    s = _resolve_session(cfg, q.get("path", [""])[0])
                    plan = purge_plan(s, cfg=cfg)
                    rejected = rejected_manifest(s)
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                eligible_raw = sum(
                    1 for entry in plan["entries"] if entry["kind"] == "raw"
                )
                self._send(json.dumps({
                    # What a confirmed delete would remove right now.
                    "files": plan["files"],
                    "images": plan["images"],
                    "bytes": plan["bytes"],
                    "raw": eligible_raw,
                    "derivatives": plan["files"] - eligible_raw,
                    "eligible_images": plan["eligible_images"],
                    "cooling_off_days": plan["cooling_off_days"],
                    "cooling_off_source": plan["cooling_off_source"],
                    "waiting": plan["waiting"],
                    "blocked": plan["blocked"],
                    "keepers_exported": plan["keepers_exported"],
                    "missing_exports": plan["missing_exports"],
                    # Every rejected file still on disk, eligible or not.
                    "rejected": rejected,
                }).encode())
            elif u.path == "/api/job":
                path = q.get("path", [""])[0]
                with _jobs_lock:
                    job = dict(_jobs.get(path, {"state": "idle"}))
                self._send(json.dumps(job).encode())
            elif u.path == "/api/tune":
                try:
                    s = _resolve_session(cfg, q.get("path", [""])[0])
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({
                    "params": load_tune(s.root()),
                    "ranges": {k: {"default": v[0], "min": v[1], "max": v[2], "step": v[3]}
                               for k, v in PARAMS.items()},
                }).encode())
            elif u.path == "/img":
                try:
                    s = _resolve_session(cfg, q.get("path", [""])[0])
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                name = Path(q.get("file", [""])[0]).name  # strip dirs
                view = q.get("view", ["proofs"])[0]
                variant = q.get("variant", [VARIANT_MONO])[0]
                if view == "grading":
                    graded = s.graded_variant_dir(variant) / name
                    proof = s.proof_neutral_dir() / name
                    f = graded if graded.is_file() else proof
                else:
                    f = _view_dir(s, view, variant) / name
                if not f.is_file():
                    # fall back to proofs for stale clients
                    f = s.proof_neutral_dir() / name
                    if not f.is_file():
                        self.send_error(404, "no such image")
                        return
                ctype = mimetypes.guess_type(str(f))[0] or "image/jpeg"
                self._send(f.read_bytes(), ctype)
            else:
                self.send_error(404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            if self._catalog_blocked(u.path):
                return
            n = int(self.headers.get("Content-Length", 0))
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self.send_error(400, "bad json")
                return
            if u.path == "/api/sessionize":
                try:
                    parent = _allowed_source(Path(str(data.get("path", ""))))
                except (OSError, ValueError) as e:
                    self.send_error(400, str(e))
                    return
                mode = str(data.get("mode") or "copied")
                ranges = data.get("ranges")
                job_key = f"sessionize:{parent}"
                with _jobs_lock:
                    cur = _jobs.get(job_key, {}).get("state", "idle")
                    if cur == "running":
                        self.send_error(409, "sessionize already running")
                        return
                    _jobs[job_key] = {
                        "state": "running", "op": "sessionize",
                        "log": "reading folder metadata", "error": "",
                        "progress": 0, "total": len(ranges) if isinstance(ranges, list) else 0,
                        "updated": time.time(),
                    }
                t = threading.Thread(
                    target=_do_sessionize_job,
                    args=(cfg, job_key, str(parent), mode, ranges),
                    daemon=True,
                )
                t.start()
                self._send(json.dumps({"ok": True, "job": job_key}).encode())
                return
            if u.path == "/api/scan":
                try:
                    src = _allowed_source(Path(str(data.get("source", ""))))
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                try:
                    from .import_card import scan_source

                    out = scan_source(
                        cfg, src, correct_dt=data.get("correct_dt") or None
                    )
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps(out).encode())
                return
            if u.path == "/api/import":
                try:
                    src = _allowed_source(Path(str(data.get("source", ""))))
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                job_key = str(src)
                with _jobs_lock:
                    cur = _jobs.get(job_key, {}).get("state", "idle")
                    if cur == "running":
                        self.send_error(409, "import already running")
                        return
                    _jobs[job_key] = {
                        "state": "running", "op": "import",
                        "log": "reading card metadata", "error": "",
                        "progress": None, "total": None,
                        "updated": time.time(),
                    }
                t = threading.Thread(
                    target=_do_import_job,
                    args=(cfg, job_key, str(src),
                          data.get("correct_dt") or None,
                          data.get("gps") or None,
                          data.get("name") or None),
                    daemon=True,
                )
                t.start()
                self._send(json.dumps({"ok": True, "op": "import"}).encode())
                return
            if u.path == "/api/create-shoot":
                try:
                    source = _resolve_session(cfg, str(data.get("path", "")))
                    raw_stems = data.get("stems")
                    if not isinstance(raw_stems, list):
                        raise ValueError("stems must be a list of selected photos")
                    stems = list(dict.fromkeys(Path(str(stem)).stem for stem in raw_stems))
                    if not stems:
                        raise ValueError("select at least one photo")
                    name = str(data.get("name") or "").strip()
                    if not name:
                        raise ValueError("shoot name is required")
                    shoot = _create_shoot(cfg, source, name, stems)
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, "path": shoot.path,
                                       "name": shoot.name, "count": len(stems)}).encode())
                return
            if u.path == "/api/cull-mark":
                # Durable keep/reject/clear mark on one catalog row (GSD-320).
                # No session needed: the library and On This Day modes write
                # the same mark, and a newer mark wins on snapshot merge.
                try:
                    result = set_cull_mark(
                        cfg.catalog_path,
                        source=str(data.get("source") or ""),
                        relative_path=str(
                            data.get("path") or data.get("relative_path") or ""
                        ),
                        state=str(data.get("state") or data.get("mark") or ""),
                        mark_source=str(data.get("mark_source") or "web"),
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, **result}).encode())
                return
            try:
                s = _resolve_session(cfg, str(data.get("path", "")))
            except Exception as e:
                self.send_error(400, str(e))
                return
            if u.path == "/api/delete-rejected":
                if data.get("confirm") != "DELETE":
                    self.send_error(400, "confirmation required")
                    return
                try:
                    expected_files = int(data.get("expected_files"))
                except (TypeError, ValueError):
                    self.send_error(400, "review the rejected files first")
                    return
                path = str(s.root())
                with _jobs_lock:
                    busy = any(
                        job.get("state") == "running"
                        and (key == path or job.get("session") == path)
                        for key, job in _jobs.items()
                    )
                if busy:
                    self.send_error(409, "wait for the running session job to finish")
                    return
                try:
                    result = purge_rejected_masters(
                        s,
                        cfg=cfg,
                        confirm=PURGE_CONFIRM,
                        expected_files=expected_files,
                    )
                except RuntimeError as e:
                    self.send_error(409, str(e))
                    return
                self._send(json.dumps(result).encode())
            elif u.path == "/api/select":
                # backwards compat: {stem, keep: bool}
                stem = Path(str(data.get("stem", ""))).stem
                if not stem:
                    self.send_error(400, "missing stem")
                    return
                try:
                    _set_mark(s, stem, "keep" if data.get("keep") else "clear")
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(b'{"ok":true}')
            elif u.path == "/api/mark":
                stem = str(data.get("stem", ""))
                mark = str(data.get("mark", ""))
                try:
                    _set_mark(s, stem, mark)
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(b'{"ok":true}')
            elif u.path == "/api/clear":
                for d in (s.selects_dir(), s.rejects_dir()):
                    if d.is_dir():
                        for p in d.iterdir():
                            if p.is_file() and not p.name.startswith("."):
                                p.unlink()
                save_session(s)
                self._send(b'{"ok":true}')
            elif u.path == "/api/frame-gps":
                stem = str(data.get("stem", "")).strip()
                if not stem:
                    self.send_error(400, "missing stem")
                    return
                if data.get("clear"):
                    s.frame_gps.pop(stem, None)
                else:
                    gps_val = str(data.get("gps") or "").strip()
                    if not gps_val:
                        self.send_error(400, "missing gps")
                        return
                    try:
                        from .meta import parse_gps_input

                        lat_s, lon_s = parse_gps_input(gps_val)
                        s.frame_gps[stem] = f"{lat_s},{lon_s}"
                    except ValueError as e:
                        self.send_error(400, str(e))
                        return
                save_session(s)
                self._send(b'{"ok":true}')
            elif u.path == "/api/run":
                op = str(data.get("op", ""))
                if op not in ("proof", "grade", "meta", "clear-tags", "export", "preview"):
                    self.send_error(400, f"bad op {op!r}")
                    return
                path = str(s.root())
                with _jobs_lock:
                    cur = _jobs.get(path, {}).get("state", "idle")
                    if cur == "running":
                        self.send_error(409, f"{cur} already running")
                        return
                    _jobs[path] = {"state": "running", "op": op, "log": "",
                                   "progress": None, "total": None,
                                   "error": "", "updated": time.time()}
                extra = {"stock": data.get("stock"), "keywords": data.get("keywords", ""),
                         "gps": data.get("gps"), "gps_stems": data.get("gps_stems"),
                         "time_shift": data.get("time_shift"),
                         "stems": data.get("stems") or data.get("stem")}
                t = threading.Thread(target=_do_job, args=(cfg, path, op, extra),
                                     daemon=True)
                t.start()
                self._send(json.dumps({"ok": True, "op": op}).encode())
            elif u.path == "/api/tune":
                try:
                    params = save_tune(s.root(), data.get("params", {}))
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, "params": params}).encode())
            else:
                self.send_error(404)

    return ThreadingHTTPServer(("127.0.0.1", port), H)


def run_web(cfg: UserConfig, port: int = 8000) -> None:
    srv = make_server(cfg, port)
    print(f"on this day: http://127.0.0.1:{port}/today")
    print(f"cull UI: http://127.0.0.1:{port}  (archive: {cfg.archive_path()})")
    print("Ctrl-C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
