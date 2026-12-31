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
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .catalog import (
    CatalogSchemaError,
    catalog_day_counts,
    catalog_library,
    catalog_months_by_date,
    catalog_source_roots,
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
    list_jpegs,
    load_session,
    make_session_dir,
    save_session,
)
from .session import (
    frame_stem as _frame_stem,
)
from .status import build_status
from .tune import PARAMS, load_tune, save_tune

# GSD-328: Oswald Medium (SIL OFL, design/elyx/fonts/Oswald-Medium.ttf) is the
# filmstrip edge-print font. Missing file -> 404 and the CSS font stack falls
# back to Arial Narrow / system sans.
FONT_ROUTE = "/font/Oswald-Medium.ttf"
FONT_FILE = Path(__file__).resolve().parents[2] / "design" / "elyx" / "fonts" / "Oswald-Medium.ttf"
# GSD-329: JetBrainsMono NF Regular (SIL OFL) for timecode/palette mono text.
FONT_MONO_ROUTE = "/font/JetBrainsMonoNerdFont-Regular.ttf"
FONT_MONO_FILE = Path(__file__).resolve().parents[2] / "design" / "elyx" / "fonts" / "JetBrainsMonoNerdFont-Regular.ttf"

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
@font-face{font-family:"JetBrainsMono NF";src:url(/font/JetBrainsMonoNerdFont-Regular.ttf) format("truetype");font-weight:400;font-style:normal;font-display:swap}
:root{--ds-colors-page-bg:#2e3440;--ds-colors-header-bg:#2e3440;--ds-colors-panel-bg:#3b4252;--ds-colors-sidebar-bg:#2e3440;--ds-colors-strip-bg:#252b34;--ds-colors-card-bg:#21262f;--ds-colors-thumb-bg:#3b4252;--ds-colors-thumb-empty:#343b48;--ds-colors-text:#d8dee9;--ds-colors-text-secondary:#c3cad6;--ds-colors-text-muted:#9aa5b5;--ds-colors-text-dim:#7b8698;--ds-colors-text-faint:#6e788c;--ds-colors-border:#434c5e;--ds-colors-border-strong:#4c566a;--ds-colors-divider:#3b4252;--ds-colors-field-bg:#3b4252;--ds-colors-field-border:#4c566a;--ds-colors-active-bg:#4c6885;--ds-colors-active-text:#d8dee9;--ds-colors-active-border:#81a1c1;--ds-colors-tab-active-bg:#4c6885;--ds-colors-tab-active-border:#81a1c1;--ds-colors-tab-active-text:#eceff4;--ds-colors-progress-green:#88c0d0;--ds-colors-warn-amber:#ebcb8b;--ds-colors-state-finished-bg:#3f4c38;--ds-colors-state-finished-text:#b5cc9f;--ds-colors-state-session-bg:#3b4a5e;--ds-colors-state-session-text:#a8c4e4;--ds-colors-state-needs-bg:#57492f;--ds-colors-state-needs-text:#ebcb8b;--ds-colors-state-backlog-bg:#3b4252;--ds-colors-state-backlog-text:#c3cad6;--ds-colors-keep-border:#6e8f5e;--ds-colors-keep-inset:#56704d;--ds-colors-keep-bg:#3f4c38;--ds-colors-keep-text:#b5cc9f;--ds-colors-reject-border:#ac5a63;--ds-colors-reject-bg:#4e3439;--ds-colors-reject-text:#e3a6ad;--ds-colors-selected-outline:#81a1c1;--ds-colors-corrected-bg:#2e3a33;--ds-colors-marker-cut:#ebcb8b}
body{font-family:system-ui,sans-serif;background:#2e3440;color:#d8dee9;margin:0}
#layout{display:flex;min-height:100vh;background:#2e3440}
#sidebar{width:250px;flex:0 0 250px;background:#2e3440;border-right:1px solid #4c566a;transition:width .18s,flex-basis .18s;overflow-y:auto;overflow-x:hidden;position:sticky;top:0;align-self:flex-start;height:100vh}
#sidebar.collapsed{width:0;flex-basis:0;border:0}
#sidebar-inner{width:250px;padding:6px 12px 12px;box-sizing:border-box}
#sidebar-inner input{max-width:100%;box-sizing:border-box}
#catalog-search{width:100%;height:29px;box-sizing:border-box;background:#3b4252;border:1px solid #4c566a;border-radius:6px;color:#d8dee9;padding:4px 8px;font-size:12px;margin-bottom:6px}
#catalog-tree{display:flex;flex-direction:column;gap:2px;margin:6px 0 10px}
.tree-row{display:flex;align-items:center;gap:6px;border-radius:5px;padding:4px 6px;font-size:12px;cursor:pointer;color:#c3cad6;background:transparent;border:0;text-align:left;width:100%;box-sizing:border-box}
.tree-row:hover{background:#3b4252}
.tree-row.active{background:#3b4252;color:#d8dee9}
.tree-row .chev{width:14px;flex:0 0 14px;color:#7b8698;text-align:center}
.tree-row .tlabel{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tree-row .tcount{color:#6e788c;font-size:10px}
.tree-row.year{padding-left:18px}
.tree-row.month{padding-left:18px}
.tree-row.shoot,.tree-row.loose{padding-left:38px}
.tree-row.loose{color:#9aa5b5;font-style:italic}
.shoot-tab-bar{display:flex;align-items:flex-end;gap:2px;padding:0 12px;border-bottom:1px solid #4c566a;margin:0;min-width:0}
#shoot-tabs{display:flex;align-items:flex-end;gap:2px;min-width:0;flex:1;overflow-x:auto;scrollbar-width:thin}
.shoot-tab{display:inline-flex;align-items:center;padding:7px 10px;border:0;background:transparent;color:#7b8698;font-size:12px;border-radius:6px 6px 0 0;white-space:nowrap;flex:0 0 auto}
.shoot-tab.active{background:#3b4252;color:#d8dee9}
.shoot-tab:hover{color:#d8dee9}
.shoot-tab .tab-main{background:none;border:0;padding:0;color:inherit;font:inherit;cursor:pointer;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.shoot-tab .tab-close{background:none;border:0;padding:0 0 0 6px;color:inherit;font:inherit;cursor:pointer;opacity:.55;line-height:1}
.shoot-tab .tab-close:hover{opacity:1;color:#e3a6ad}
.shoot-tab.add{padding:5px 8px;font-size:14px;flex:0 0 auto}
.tab-empty{color:#6e788c;font-size:12px;padding:7px 10px}
#right-rail{width:300px;flex:0 0 300px;background:#2e3440;border-left:1px solid #4c566a;padding:12px;box-sizing:border-box;display:flex;flex-direction:column;gap:8px;overflow:auto;max-height:100vh;position:sticky;top:0}
#right-rail.collapsed{display:none}
.rail-divider{height:1px;background:#4c566a;margin:2px 0}
#pane-icons{display:flex;flex-wrap:wrap;gap:4px;border-bottom:1px solid #4c566a;padding-bottom:8px}
.pane-icon{display:flex;flex-direction:column;align-items:center;gap:2px;border:0;background:transparent;color:#7b8698;border-radius:5px;padding:5px 4px;font-size:15px;cursor:pointer;flex:1 1 30%}
.pane-icon span{font-size:9px;letter-spacing:.02em;white-space:nowrap}
#map-panel input{width:auto}
#map-panel #map-search{left:8px;right:8px;max-width:none}
#map-panel #map-tools{left:8px;right:8px;top:auto;bottom:8px;max-width:none}
.pane-icon:hover{color:#d8dee9}
.pane-icon.active{background:#3b4252;color:#d8dee9}
.rail-pane{display:none;flex-direction:column;gap:10px;align-items:stretch}
.rail-pane.active{display:flex}
.rail-pane input,.rail-pane select{width:100%;box-sizing:border-box}
.rail-pane input[type=range]{width:auto;flex:1}
.rail-pane input[type=checkbox]{width:auto;flex:0 0 auto}
.rail-pane .pane-group{display:flex;flex-direction:column;gap:10px}
.pane-note{color:#9aa5b5;font-size:12px;line-height:1.4;margin:0}
.sz-panel{width:100%}
.cal-card{background:#2e3440;border:1px solid #434c5e;border-radius:8px;padding:10px 12px;display:flex;flex-direction:column;gap:6px}
.cal-head{display:flex;justify-content:space-between;align-items:center;width:100%}
.cal-title{display:flex;align-items:center;gap:6px;font-size:15px}
#cal-month{color:#d8dee9}#cal-year{color:#a8c4e4}
.cal-nav{display:flex;align-items:center;gap:8px}
.cal-nav button{border:0;background:transparent;color:#7b8698;font-size:14px;padding:2px 4px;cursor:pointer}
#cal-today{font-size:10px;letter-spacing:.12em}
.cal-weekdays{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));width:100%}
.cal-weekdays span{color:#6e788c;font-size:9px;letter-spacing:.08em;text-align:center}
#cal-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:1px;width:100%}
.cal-cell{position:relative;display:flex;flex-direction:column;align-items:center;gap:1px;padding:4px 0;border:0;background:transparent;border-radius:4px;color:#c3cad6;font-size:11px;cursor:pointer;min-height:22px}
.cal-cell:hover{background:#3b4252}
.cal-cell.out{color:#6e788c}
.cal-cell.today{background:#81a1c1;color:#000}
.cal-cell.selected{outline:1px solid #81a1c1}
.cal-dot{width:5px;height:5px;border-radius:50%;background:#88c0d0;box-sizing:border-box}
.cal-cell.out .cal-dot{background:#5e6b80}
.cal-cell.today .cal-dot{background:#000}
#otd-caption{width:100%;color:#7b8698;font-size:11px}
.sz-panel{display:flex;flex-direction:column;gap:8px;width:100%}
.sz-title{color:#d8dee9;font-size:13px}
.sz-sub{color:#7b8698;font-size:11px;width:100%}
#sz-selinfo{color:#a8c4e4;font-size:12px}
#sz-folder{color:#7b8698;font-size:10px;word-break:break-all}
.sz-label{color:#7b8698;font-size:11px;letter-spacing:.12em;text-transform:uppercase}
.sz-panel button{width:100%;box-sizing:border-box;text-align:left}
.sz-panel button.sz-mode.active{border-color:#81a1c1;background:#4c6885;color:#d8dee9}
#sz-ranges{display:flex;flex-direction:column;gap:6px;width:100%}
.sz-range-row{display:flex;flex-direction:column;gap:3px;padding:4px 0;border-bottom:1px solid #3b4252}
.sz-range-row .ranks{color:#c3cad6;font-size:12px}
.sz-range-row input{width:100%;box-sizing:border-box;background:#3b4252;border:1px solid #4c566a;border-radius:6px;color:#d8dee9;padding:6px 10px;font-size:13px}
.sz-range-row .rmeta{color:#7b8698;font-size:11px}
#sz-status{color:#7b8698;font-size:11px;width:100%}
#sz-footer{color:#7b8698;font-size:11px;width:100%}
.palette-overlay{position:fixed;inset:0;z-index:80;background:rgba(0,0,0,.62);display:none;align-items:flex-start;justify-content:center;padding-top:96px;box-sizing:border-box}
.palette-overlay.open{display:flex}
.palette-box{width:720px;max-width:94vw;background:#3b4252;border:1px solid #4c566a;border-radius:10px;overflow:hidden;display:flex;flex-direction:column;box-shadow:0 18px 50px rgba(0,0,0,.5)}
.palette-search{display:flex;align-items:center;gap:10px;padding:13px 16px;border-bottom:1px solid #3b4252}
.palette-glyph{color:#7b8698;font-size:12px;font-family:"JetBrainsMono NF",ui-monospace,monospace}
#palette-input{flex:1;background:transparent;border:0;outline:none;color:#d8dee9;font-size:15px;padding:0}
.palette-body{display:flex;align-items:stretch;min-height:300px;max-height:60vh}
#palette-list{width:452px;flex:0 0 452px;box-sizing:border-box;padding:10px 8px;display:flex;flex-direction:column;gap:2px;overflow:auto}
.palette-group{color:#6e788c;font-size:10px;letter-spacing:.14em;padding:8px 10px 3px;text-transform:uppercase}
.palette-item{display:flex;align-items:center;gap:10px;padding:8px 10px;border:0;background:transparent;border-radius:6px;color:#c3cad6;cursor:pointer;text-align:left;width:100%;box-sizing:border-box;font-size:13px}
.palette-item:hover,.palette-item.active{background:#3b4252;color:#d8dee9}
.palette-item .p-glyph{width:20px;flex:0 0 20px;text-align:center}
.palette-item .p-label{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.palette-item .p-keys{color:#7b8698;font-size:11px;font-family:"JetBrainsMono NF",ui-monospace,monospace;white-space:nowrap}
.palette-preview{width:268px;flex:1;background:#2e3440;padding:14px 16px;box-sizing:border-box;display:flex;flex-direction:column;gap:8px;overflow:auto}
.palette-preview .pv-title{color:#d8dee9;font-size:14px}
.palette-preview .pv-desc{color:#9aa5b5;font-size:12px;line-height:1.35}
.palette-preview .pv-label{color:#7b8698;font-size:11px;letter-spacing:.12em;text-transform:uppercase}
.palette-preview .pv-chips{display:flex;gap:6px;flex-wrap:wrap}
.palette-preview .pv-chip{background:#3b4252;border:1px solid #4c566a;border-radius:4px;padding:3px 7px;color:#c3cad6;font-size:11px;font-family:"JetBrainsMono NF",ui-monospace,monospace}
.palette-preview .pv-meta{color:#7b8698;font-size:11px;line-height:1.35}
.palette-footer{display:flex;justify-content:space-between;align-items:center;background:#2e3440;padding:9px 16px;color:#7b8698;font-size:11px}
.palette-footer .p-brand{color:#6e788c}
#lib-hide-label{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:#c3cad6;white-space:nowrap}
#lib-hide-label input{padding:0;margin:0;accent-color:#81a1c1}
.fcard.selected{outline:2px solid #81a1c1;outline-offset:-2px}

#main{min-width:0;flex:1;display:flex;flex-direction:column}
#controls{position:sticky;top:0;z-index:5;background:#2e3440}
header{padding:10px 16px;background:#2e3440;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
#topbar{justify-content:flex-start;border-bottom:1px solid #4c566a}
#b-palette{margin-left:auto}
#task-progress{display:grid;grid-template-columns:minmax(120px,1fr) 130px 42px;gap:8px;align-items:center;width:min(420px,38vw);font-size:12px;color:#c3cad6}
#job{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#ebcb8b}
#progress-track{height:7px;border-radius:5px;background:#434c5e;overflow:hidden}
#progress-fill{display:block;width:0;height:100%;background:#88c0d0;transition:width .2s}
#progress-track.indeterminate #progress-fill{width:35%;animation:progress-slide 1.2s ease-in-out infinite alternate}
#progress-percent{color:#9aa5b5;text-align:right;font:11px "JetBrainsMono NF",ui-monospace,monospace}
@keyframes progress-slide{from{transform:translateX(0)}to{transform:translateX(85px)}}
.mode-controls{display:none}
.mode-controls.active{display:flex}
select,button{background:#3b4252;color:#d8dee9;border:1px solid #4c566a;border-radius:6px;padding:6px 10px;font-size:14px}
button{cursor:pointer}button:hover{background:#4c6885}
button.danger{color:#e3a6ad;border-color:#ac5a63}
button.primary{color:#d8dee9;border-color:#81a1c1;background:#4c6885;font-weight:700}
#bar{font-size:13px;color:#9aa5b5}
#help{font-size:12px;color:#7b8698}
#grid{display:flex;flex-direction:column;gap:0;padding:12px;background:#2e3440}
.sheet-row{display:grid;gap:10px;padding:0 10px 12px;background:#21262f;border-top:1px solid #434c5e}
.map-overlay{position:absolute;top:8px;z-index:400;background:#3b4252;border:1px solid #4c566a;border-radius:6px;padding:8px 10px;font-size:13px;display:flex;gap:8px;flex-direction:column;max-width:min(440px,70vw)}
#map-search{left:8px}
#map-tools{right:8px;flex-direction:row;align-items:center;flex-wrap:wrap;max-width:90vw}
#map-search-form{display:flex;gap:6px;align-items:center}
#map-address{width:min(280px,48vw)}
#map-search-status,.map-attribution{font-size:11px;color:#9aa5b5}
#map-search-results{display:flex;flex-direction:column;gap:4px;max-height:170px;overflow:auto}
#map-search-results:empty{display:none}
.map-result{width:100%;text-align:left;white-space:normal}
.row-note{grid-column:1/-1;display:flex;justify-content:space-evenly;gap:24px;background:#21262f;border-bottom:1px solid #3b4252;color:#c3cad6;font:600 10px/1.3 ui-monospace,monospace;letter-spacing:.22em;text-transform:uppercase;padding:8px 2px 10px}
.edge-cell{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden}
.edge-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.edge-arrow{flex:0 0 auto;color:#d8dee9;font-size:14px;letter-spacing:0}
.fig{position:relative;cursor:pointer;border:2px solid transparent;overflow:hidden;background:#21262f}
.frame-head{height:24px;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:0 4px;color:#d8dee9;font:600 11px/1.1 "JetBrainsMono NF",ui-monospace,monospace;letter-spacing:.09em;text-transform:uppercase}
.frame-stock{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.frame-time{white-space:nowrap}
.frame-no{white-space:nowrap;font-size:12px;letter-spacing:.12em}
.fig img{width:100%;height:var(--thumb-height,220px);object-fit:cover;display:block}
#thumb-size-control{display:flex;align-items:center;gap:7px;color:#c3cad6;font-size:12px;white-space:nowrap}
#thumb-size{width:130px;accent-color:#81a1c1;padding:0;border:0;background:transparent}
#thumb-size-value{min-width:42px;color:#d8dee9;font:600 11px "JetBrainsMono NF",ui-monospace,monospace;text-align:right}
.fig.focus{border-color:#d8dee9}
.fig.kept{border-color:#6e8f5e}
.fig.kept.focus{border-color:#ebcb8b}
.fig.rejected{border-color:#7b8698;opacity:.55}
.fig.rejected.focus{border-color:#d8dee9}
.fig.grade-selected{outline:3px solid #81a1c1;outline-offset:-3px}
.pick-toggle{position:absolute;top:30px;left:8px;z-index:2;margin:0;padding:2px 4px;border:0;border-radius:0;background:rgba(0,0,0,.72);color:#fff;font:600 14px/1.1 ui-monospace,monospace;letter-spacing:.04em;cursor:pointer}
.pick-toggle:hover{background:rgba(0,0,0,.9)}
#light{position:fixed;inset:0;background:rgba(0,0,0,.95);display:none;z-index:20;flex-direction:column;align-items:center;justify-content:center}
#light.open{display:flex}
#light img{max-width:96vw;max-height:88vh;object-fit:contain;border:3px solid #4c566a;border-radius:8px}
#light.kept img{border-color:#6e8f5e}
#light.rejected img{border-color:#ac5a63}
#lightcap{margin-top:8px;font-size:14px;color:#c3cad6}
#lightmeta{display:none}
header.sub{background:#3b4252;font-size:12px}
.pill{display:inline-block;padding:2px 8px;border-radius:10px;margin-right:6px;background:#434c5e;color:#c3cad6;border:1px solid #4c566a}
.pill.on{background:#3f4c38;color:#b5cc9f;border-color:#6e8f5e}
#meta-cur{font-size:12px;color:#7b8698}
button:disabled{opacity:.4;cursor:not-allowed}
input{background:#3b4252;color:#d8dee9;border:1px solid #4c566a;border-radius:6px;padding:6px 10px;font-size:14px}
#tune{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.tctl{display:flex;gap:6px;align-items:center;font-size:12px;color:#c3cad6}
.tctl input[type=range]{width:110px;accent-color:#81a1c1;padding:0;border:none;background:transparent}
.tctl b{color:#d8dee9;min-width:42px;text-align:right;font-weight:600}
@media(max-width:700px){#sidebar{position:fixed;top:0;bottom:0;z-index:15;box-shadow:8px 0 20px #0008}#sidebar.collapsed{box-shadow:none}#tune{width:100%}.tctl{flex:1 1 130px}}
#cat-panel{background:#2e3440}
#cat-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:12px 16px;background:#3b4252;border-bottom:1px solid #434c5e}
#cat-bar input,#cat-bar select{font-size:13px}
#cat-title{color:#88c0d0;font:600 12px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase}
#cat-counts{padding:8px 16px;color:#c3cad6;font:12px "JetBrainsMono NF",ui-monospace,monospace;background:#343b48;border-bottom:1px solid #434c5e}
.cgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;padding:12px 16px}
.ccard{background:#21262f;border:1px solid #434c5e;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;cursor:pointer}
.ccard.keep{border-color:#6e8f5e;box-shadow:0 0 0 1px #56704d inset}
.ccard.reject{border-color:#ac5a63;opacity:.55}
.ccard img.cthumb{width:100%;height:150px;object-fit:cover;display:block;background:#3b4252}
.cbadges{display:flex;justify-content:space-between;gap:6px;padding:6px 8px 0;font:600 10px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}
.cstate{padding:1px 5px;border-radius:4px;background:#3b4252;color:#c3cad6}
.cstate.keep{background:#3f4c38;color:#b5cc9f}
.cstate.reject{background:#4e3439;color:#e3a6ad}
.cname{padding:6px 8px 0;font:12px "JetBrainsMono NF",ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.csub{padding:2px 8px;color:#7b8698;font-size:11px}
.cacts{display:flex;gap:6px;padding:8px}
.cacts button{padding:2px 8px;font-size:11px}
.year-group h2{font:600 13px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase;color:#d8dee9;padding:12px 16px 0;margin:0}
.year-group h2 .count{color:#7b8698;font-weight:400;letter-spacing:0}
.cnote{padding:8px 16px;color:#7b8698;font-size:12px}
#cat-modal{position:fixed;inset:0;background:rgba(0,0,0,.9);display:none;align-items:center;justify-content:center;z-index:60;padding:20px}
#cat-modal.open{display:flex}
#cat-modal .cm-box{background:#3b4252;border:1px solid #4c566a;border-radius:8px;max-width:min(2600px,98vw);max-height:98vh;overflow:auto}
#cat-modal img{display:block;max-width:100%;max-height:92vh;margin:0 auto;background:#000}
#cat-modal video{display:block;max-width:100%;max-height:92vh;margin:0 auto;background:#000}
#cat-modal .cm-meta{padding:10px 12px;font:12px "JetBrainsMono NF",ui-monospace,monospace;color:#c3cad6;line-height:1.5}
.fplay{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#eceff4;font-size:34px;text-shadow:0 2px 10px rgba(0,0,0,.85);pointer-events:none}
.fbadge.video{background:var(--ds-colors-state-session-bg,#1d2f44);color:var(--ds-colors-state-session-text,#a8c8ee)}
.cthumb-wrap{position:relative}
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
.fbadge.soft{left:auto;right:8px;background:var(--ds-colors-state-needs-bg,#402d12);color:var(--ds-colors-state-needs-text,#ffd479)}
.fcard .cacts{position:absolute;left:0;right:0;bottom:0;display:flex;gap:4px;padding:4px 6px;background:rgba(0,0,0,.78);opacity:0;transition:opacity .12s;pointer-events:none}
.fcard:hover .cacts,.fcard:focus-within .cacts{opacity:1;pointer-events:auto}
.fcard .cacts button{padding:1px 6px;font-size:10px;border-radius:4px}
.film-card .pick-toggle{top:auto;bottom:6px;left:6px;opacity:0;transition:opacity .12s}
.film-card:hover .pick-toggle,.film-card.focus .pick-toggle,.film-card.grade-selected .pick-toggle{opacity:1}
/* GSD-340: look-comparison grid overlay */
.lg-overlay{position:fixed;inset:0;z-index:70;background:rgba(0,0,0,.86);display:none;align-items:center;justify-content:center;padding:20px}
.lg-overlay.open{display:flex}
.lg-box{background:var(--ds-colors-panel-bg,#3b4252);border:1px solid var(--ds-colors-border-strong,#4c566a);border-radius:10px;max-width:min(1180px,96vw);max-height:94vh;display:flex;flex-direction:column;overflow:hidden;width:min(1180px,96vw)}
.lg-head{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 14px;border-bottom:1px solid var(--ds-colors-border,#434c5e);font-size:13px;color:var(--ds-colors-text,#d8dee9)}
.lg-tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:8px;padding:12px;overflow:auto}
.lg-tile{background:var(--ds-colors-card-bg,#21262f);border:2px solid transparent;border-radius:6px;overflow:hidden;cursor:pointer;padding:0;display:flex;flex-direction:column;color:var(--ds-colors-text-secondary,#c3cad6)}
.lg-tile:hover{border-color:var(--ds-colors-border-strong,#4c566a)}
.lg-tile.sel{border-color:var(--ds-colors-active-border,#81a1c1)}
.lg-tile img{width:100%;height:130px;object-fit:cover;display:block;background:var(--ds-colors-strip-bg,#000)}
.lg-tile span{padding:4px 6px;font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:left}
.lg-foot{display:flex;gap:10px;align-items:center;padding:10px 14px;border-top:1px solid var(--ds-colors-border,#434c5e)}
#lg-status{color:var(--ds-colors-state-session-text,#a8c4e4);font-size:12px;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* GSD-346 duplicate marks */
.fbadge.dupe{top:auto;bottom:6px;left:6px;background:var(--ds-colors-state-needs-bg,#402d12);color:var(--ds-colors-state-needs-text,#ebcb8b)}
.fbadge.dupe.delete{background:var(--ds-colors-reject-bg,#4e3439);color:var(--ds-colors-reject-text,#e3a6ad)}
.fbadge.dupe.kept{background:var(--ds-colors-keep-bg,#3f4c38);color:var(--ds-colors-keep-text,#b5cc9f)}
.dm-summary{padding:8px 14px;color:var(--ds-colors-text-secondary,#c3cad6);font-size:12px;border-bottom:1px solid var(--ds-colors-border,#434c5e)}
.dm-twins{display:flex;flex-direction:column;gap:6px;padding:10px 14px;overflow:auto;max-height:60vh}
.dm-row{display:flex;align-items:center;gap:10px;background:var(--ds-colors-card-bg,#21262f);border:1px solid var(--ds-colors-border,#434c5e);border-radius:6px;padding:6px 8px}
.dm-row.is-query{border-color:var(--ds-colors-active-border,#81a1c1)}
.dm-row.mark-delete{border-color:var(--ds-colors-reject-border,#ac5a63)}
.dm-row.mark-keep{border-color:var(--ds-colors-keep-border,#6e8f5e)}
.dq-table{width:100%;border-collapse:collapse;font-size:12px}
.dq-table td{padding:4px 10px;border-bottom:1px solid var(--ds-colors-divider,#3b4252);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:560px;text-align:left}
.dq-keeper{color:var(--ds-colors-keep-text,#b5cc9f)}
.dq-queued{color:var(--ds-colors-text-secondary,#c3cad6);padding-left:24px !important}
.dq-blocked{color:var(--ds-colors-warn-amber,#ebcb8b)}
.dq-actions{flex-wrap:wrap}
#dq-note{flex:1 1 180px;min-width:140px}
#dq-msg{color:var(--ds-colors-state-session-text,#a8c4e4);font-size:12px}
.lib-queue-panel{border:1px solid var(--ds-colors-border,#434c5e);border-radius:7px;background:var(--ds-colors-surface,#2e3440);padding:9px;display:flex;flex-direction:column;gap:8px}
.lib-queue-head{display:flex;flex-direction:column;gap:3px}
.lib-queue-title{font-size:12px;color:var(--ds-colors-text,#eceff4)}
.lib-queue-summary{font-size:11px;color:var(--ds-colors-text-secondary,#c3cad6)}
.lib-queue-list{max-height:190px;overflow:auto;display:flex;flex-direction:column;gap:5px}
.lib-queue-row{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;font-size:10px;color:var(--ds-colors-text-secondary,#c3cad6);border-top:1px solid var(--ds-colors-divider,#3b4252);padding-top:5px}
.lib-queue-path{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lib-queue-size{flex:0 0 auto;color:var(--ds-colors-text,#eceff4)}
.lib-queue-empty{font-size:11px;color:var(--ds-colors-text-secondary,#c3cad6);margin:0}
.dm-keeper{flex:0 0 auto;font-size:10px;letter-spacing:.1em;text-transform:uppercase;color:var(--ds-colors-keep-text,#b5cc9f)}
.dm-path{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;color:var(--ds-colors-text-secondary,#c3cad6)}
.dm-size{flex:0 0 auto;color:var(--ds-colors-text-dim,#7b8698);font-size:11px}
.dm-row button{flex:0 0 auto;padding:3px 8px;font-size:11px}
</style></head><body>
<div id="layout">
<aside id="sidebar">
<div id="sidebar-inner">
<input id="catalog-search" placeholder="search catalog" size="20" title="search catalog by filename, or by session name" aria-label="search catalog">
<div id="catalog-tree" aria-label="catalog and shoots tree"></div>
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
<button id="b-sidebar-toggle" aria-label="collapse shoots sidebar">☰</button>
<button id="b-palette" title="command palette (⌘K / Ctrl-K)" aria-label="open command palette">⌘K</button>
<button id="b-toggle-right" title="toggle right sidebar" aria-label="toggle right sidebar">▥</button>
<div id="task-progress" aria-live="polite">
<span id="job">ready</span>
<div id="progress-track"><span id="progress-fill"></span></div>
<span id="progress-percent"></span>
</div>
</header>
<div class="shoot-tab-bar">
<div id="shoot-tabs" aria-label="open shoots and months"></div>
<button class="shoot-tab add" id="b-new-shoot-tab" title="import a card into today's inbox">+</button>
</div>
<header class="sub">
<span id="pills"></span>
<span id="bar"></span>
</header>
</div>
<div id="grid"></div>
<div id="cat-panel" style="display:none">
<div id="cat-bar">
<strong id="cat-title"></strong>
<span id="cat-status" style="color:#aaa;font-size:12px"></span>
</div>
<div id="cat-counts"></div>
<div id="cat-grid"></div>
<div id="cat-sentinel" style="height:8px"></div>
</div>
<div id="cat-modal" onclick="if(event.target===this)closeCatModal()">
  <div class="cm-box"><img id="cat-modal-img" alt="enlarged preview"><video id="cat-modal-video" controls playsinline preload="metadata" style="display:none"></video><div class="cm-meta" id="cat-modal-meta"></div></div>
</div>
<div id="dupe-modal" class="lg-overlay" onclick="if(event.target===this)closeDupes()">
 <div class="lg-box">
  <div class="lg-head"><strong id="dm-title">duplicates</strong><button id="dm-close">close</button></div>
  <div id="dm-summary" class="dm-summary"></div>
  <div id="dm-twins" class="dm-twins"></div>
  <div class="lg-foot"><span id="dm-status"></span><button id="dm-keep-others">keep this, queue the rest</button></div>
 </div>
</div>
<div id="dq-modal" class="lg-overlay" onclick="if(event.target===this)closeDq()">
 <div class="lg-box">
  <div class="lg-head"><strong>delete queue</strong><button id="dq-close">close</button></div>
  <div id="dq-status" class="dm-summary"></div>
  <div id="dq-body" style="overflow:auto;max-height:56vh"></div>
  <div class="lg-foot dq-actions">
   <input id="dq-note" placeholder="approval note (optional)" maxlength="180">
   <button id="dq-build">build list</button>
   <button id="dq-approve">approve as JD</button>
   <button id="dq-delete" class="danger">delete now</button>
   <span id="dq-msg"></span>
  </div>
 </div>
</div>
<div id="look-grid" class="lg-overlay" onclick="if(event.target===this)lgClose()">
 <div class="lg-box">
  <div class="lg-head"><strong id="lg-title">look grid</strong><button id="lg-close">close</button></div>
  <div class="lg-tiles" id="lg-tiles"></div>
  <div class="lg-foot"><span id="lg-status"></span><button id="lg-apply" class="primary" disabled>use on this frame</button><button id="lg-default" disabled>make session default</button></div>
 </div>
</div>
<div id="light"><div id="lightmeta"></div><img id="lightimg"><div id="lightcap"></div></div>
</main>
<aside id="right-rail" aria-label="control panes">
<div id="pane-icons" role="tablist" aria-label="control panes">
<button class="pane-icon" data-pane="cull" title="cull controls">⚑<span>cull</span></button>
<button class="pane-icon" data-pane="grade" title="grade controls">◐<span>grade</span></button>
<button class="pane-icon" data-pane="tag" title="tag controls">✎<span>tag</span></button>
<button class="pane-icon" data-pane="export" title="export controls">⇪<span>export</span></button>
<button class="pane-icon" data-pane="sessionize" title="sessionize panel">✂<span>sessionize</span></button>
<button class="pane-icon" data-pane="calendar" title="On This Day calendar">◷<span>on this day</span></button>
</div>
<section id="pane-cull" class="rail-pane">
<p class="pane-note" id="note-cull" style="display:none">Cull marks on On This Day frames use the keep/reject buttons on each card. Open a shoot or month tab to filter and search here.</p>
<div class="pane-group" id="cull-session-controls">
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
</div>
<div class="pane-group" id="cull-library-controls" style="display:none">
<div id="lib-filters" class="pane-group">
<input id="lib-month" size="8" placeholder="YYYY-MM" title="folder month, e.g. 2021-09">
<input id="lib-md" size="6" placeholder="MM-DD" title="capture day across years, e.g. 09-19">
<input id="lib-name" size="18" placeholder="filename" title="part of the file name">
<select id="lib-format" title="file format"><option value="">any format</option><option value="raw">raw</option><option value="jpeg">jpeg</option><option value="tiff">tiff</option><option value="png">png</option><option value="heic">heic</option><option value="image">other image</option><option value="video">video</option></select>
<select id="lib-state" title="cull mark"><option value="all">any state</option><option value="unmarked">unmarked</option><option value="keep">keep</option><option value="reject">reject</option></select>
<select id="lib-sort" title="row order"><option value="date">newest date</option><option value="softest">softest first</option><option value="sharpest">sharpest first</option><option value="size">largest files first</option></select>
 <label id="lib-hide-label" title="hide frames that already belong to a session"><input type="checkbox" id="lib-hide-session"> hide in-session</label>
 <label id="lib-dupes-label" title="show only files that have duplicate copies; a set leaves this view once you queue one of its copies for deletion" style="display:inline-flex;align-items:center;gap:4px;font-size:12px;color:#c3cad6;white-space:nowrap"><input type="checkbox" id="lib-dupes"> duplicates</label>
 <select id="lib-dupe-state" title="duplicate mark state" style="display:none"><option value="all">any dupe mark</option><option value="delete">queued delete</option><option value="keep">kept</option><option value="unmarked">unmarked</option></select>
 <button id="lib-dupe-export" title="download the queued deletion list (owner-marked copies)" style="display:none">export delete list</button>
 <button id="lib-search">search</button>
</div>
<section id="lib-delete-queue-panel" class="lib-queue-panel" aria-labelledby="lib-delete-queue-title">
 <div class="lib-queue-head">
  <strong id="lib-delete-queue-title" class="lib-queue-title">Files marked for deletion</strong>
  <span id="lib-delete-queue-summary" class="lib-queue-summary" aria-live="polite">Loading queue…</span>
 </div>
 <div id="lib-delete-queue-list" class="lib-queue-list"><p class="lib-queue-empty">Loading queued files…</p></div>
 <button id="lib-delete-queue-review" class="primary">review, approve &amp; delete…</button>
</section>
</div>
</section>
<section id="pane-grade" class="rail-pane">
<p class="pane-note" id="note-grade" style="display:none">Grading applies to a shoot. Open a shoot tab from the left tree first.</p>
<label>film stock <select id="stock" title="film stock for grade + preview">
<option value="acros">acros</option><option value="acros-ye">acros-ye</option>
<option value="acros-r">acros-r</option><option value="acros-g">acros-g</option>
<option value="astia">astia</option><option value="velvia">velvia</option><option value="pro-neg-hi">pro-neg-hi</option>
</select></label>
<label id="variant-control" style="display:none;font-size:12px;color:#aaa">variant
<select id="variant" title="mono (Acros) or color grade"><option value="mono">mono</option><option value="color">color</option></select></label>
<span style="color:#9ccc9c">grade tune:</span>
<span id="tune"></span>
<button id="b-preview" title="render all non-rejected frames with current settings">refresh previews</button>
<button id="b-grade" title="develop all picked and unselected frames, excluding rejects">grade all</button>
<button id="b-tune-reset" title="reset tune to defaults">reset</button>
<span id="grade-selection" style="color:#90caf9"></span>
<span style="font-size:11px;color:#888">[ ] or Shift-click selects; no selection means all non-rejected frames</span>
<button id="b-select-visible" title="select every visible frame for a partial grade">select visible</button>
<button id="b-grade-clear" title="clear the comparison selection">clear selection</button>
<div class="rail-divider"></div>
<div class="sz-label">compare looks (focused frame)</div>
<button id="b-grid-stocks" title="render the focused frame with every film stock">grid: film stocks</button>
<button id="b-grid-steps" title="render the focused frame with ±1-step tune changes">grid: tune steps</button>
<button id="b-create-shoot" class="primary" title="create a separate shoot from selected photos">create shoot from selected</button>
</section>
<section id="pane-tag" class="rail-pane">
<p class="pane-note" id="note-tag" style="display:none">Tagging applies to a shoot. Open a shoot tab from the left tree first.</p>
<input id="gps" placeholder="GPS coordinates (LAT,LON)" size="26" title="apply GPS only to images selected with [x]">
<input id="shift" placeholder="+2h / -90m" size="10" title="shift capture dates (camera clock fix)">
<input id="kw" placeholder="keywords, comma separated" size="22">
<button id="b-meta" title="apply keywords and time shift; GPS is limited to [x] images">tag</button>
<button id="b-clear-tags" title="remove keyword tags from this session's JPEGs">clear tags</button>
<button id="b-map-toggle" title="pick location on a map">map</button>
<span id="meta-cur"></span>
<div id="map-panel" style="display:none;height:300px;background:#141414;border:1px solid #222;position:relative">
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
</section>
<section id="pane-export" class="rail-pane">
<p class="pane-note" id="note-export" style="display:none">Export applies to a shoot. Open a shoot tab from the left tree first.</p>
<label>preview <select id="export-view"><option value="print">print</option><option value="web">web</option></select></label>
<label style="font-size:13px;color:#aaa;cursor:pointer"><input type="checkbox" id="strip-meta" checked style="vertical-align:middle"> strip GPS/serials</label>
<button id="b-export" title="write print + web JPEGs from picked, non-rejected grades">export picks</button>
</section>
<section id="pane-sessionize" class="rail-pane">
<div id="sessionize-panel" class="sz-panel">
<div class="sz-title">Sessionize</div>
<div class="sz-sub">Split the visible frames into named shoots.</div>
<div id="sz-selinfo">click a photo, shift-click to select a range</div>
<div id="sz-folder"></div>
<input id="sz-new-name" placeholder="session name (e.g. reception)" title="name for the new session" aria-label="new session name">
<button id="sz-create-new" title="create a new session from the shots selected in the center pane">create new session</button>
<div class="sz-sub">Select shots in the center pane first — shift-click a range in a month tab, or [x] shots in a shoot — then name and create the session here.</div>
<div class="rail-divider"></div>
<div class="sz-label">mode</div>
<button id="sz-mode-copied" class="sz-mode active" data-mode="copied">copied — new shoot</button>
<button id="sz-mode-referenced" class="sz-mode" data-mode="referenced">referenced — backlog</button>
<div class="rail-divider"></div>
<div class="sz-label">splits</div>
<button id="b-split-before">split before selection</button>
<button id="b-split-after">split after selection</button>
<button id="b-remove-marker">remove marker at selection start</button>
<div class="rail-divider"></div>
<div class="sz-label">ranges</div>
<div id="sz-ranges"></div>
<div class="rail-divider"></div>
<button id="sz-confirm" class="primary" disabled>confirm — create sessions</button>
<div id="sz-status"></div>
<div id="sz-footer"></div>
</div>
</section>
<section id="pane-calendar" class="rail-pane">
<div id="calendar-card" class="cal-card">
<div class="cal-head">
<div class="cal-title"><span id="cal-month">Dec</span><span id="cal-year">2026</span></div>
<div class="cal-nav"><button id="cal-prev" title="previous month">‹</button><button id="cal-today" title="current month">TODAY</button><button id="cal-next" title="next month">›</button></div>
</div>
<div class="cal-weekdays"><span>MON</span><span>TUE</span><span>WED</span><span>THU</span><span>FRI</span><span>SAT</span><span>SUN</span></div>
<div id="cal-grid"></div>
</div>
<div id="otd-caption"></div>
<span id="otd-filters" style="display:flex;gap:8px;align-items:center">
<label>On This Day (MM-DD) <input id="otd-day" size="6" placeholder="MM-DD"></label>
<button id="otd-go">show</button>
</span>
</section>
</aside>
</div>
<div id="palette" class="palette-overlay" aria-hidden="true">
<div class="palette-box" role="dialog" aria-label="Command palette">
<div class="palette-search"><span class="palette-glyph">⌘K</span><input id="palette-input" placeholder="search commands…" autocomplete="off" spellcheck="false" aria-label="Search commands"></div>
<div class="palette-body">
<div id="palette-list" role="listbox"></div>
<div class="palette-preview" id="palette-preview"></div>
</div>
<div class="palette-footer"><span id="palette-hints">↑↓ navigate · ⏎ run · esc close</span><span class="p-brand">domestic-soul-sniper</span></div>
</div>
</div>
<script>
let SESS=null, ITEMS=[], FOCUS=0, FULL=false, MODE='proofs', VIEW='proofs', POLL=null, THUMB=240;
let VARIANT='mono';
let GRADE_SELECTED=new Set(), SELECT_ANCHOR=0, PREVIEW_STEMS=new Set(), FRAME_KEYWORDS={}, SHOOT_GPS='', SHOOT_TAGS=[];
let SESSIONS=[], TUNE_PREVIEW_TIMER=null, PREVIEW_BUSY=false, PREVIEW_PENDING=false, IMAGE_VERSION=0;
let OPEN_TABS=[], ACTIVE_TAB=null, PANE='cull', LIB_NO_SESSION=false, TABS_READY=false;
const PANES=['cull','grade','tag','export','sessionize','calendar'];
const PANE_TO_MODE={cull:'proofs',grade:'grading',export:'export'};
const SIDEBAR_LS_KEY='dss.sidebar.v1';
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
  const prevPaths=new Set((SESSIONS||[]).map(s=>s.path));
  try{
    SESSIONS=await api('/api/sessions');
  }catch(e){
    document.getElementById('bar').textContent='sessions failed: '+e.message;
    SESSIONS=[];
  }
  // Sessions that appeared since the last load (just created): open their
  // tree branches so they are actually visible in the left pane.
  if(prevPaths.size)SESSIONS.forEach(s=>{
    if(!prevPaths.has(s.path))expandTreeToMonth(String(s.date||'').slice(0,7));
  });
  if(SESSIONS.length){
    if(!SESS||!SESSIONS.some(s=>s.path===SESS))SESS=SESSIONS[0].path;
  }else if(TABS_READY){
    document.getElementById('bar').textContent='no sessions — run photo import first';
  }
  pruneSessionTabs();
  renderCatalogTree();
  if(!TABS_READY){TABS_READY=true;initTabs();}
  else if(ACTIVE_TAB&&ACTIVE_TAB.kind==='session'&&ACTIVE_TAB.path===SESS){load();loadTune();renderTabs();}
}
function selectSession(path){
  openSessionTab(path);
}
function applySessionMode(mode){
  clearTimeout(TUNE_PREVIEW_TIMER);
  MODE=mode;
  VIEW=mode==='proofs'?'proofs':mode==='grading'?'grading':document.getElementById('export-view').value;
  if(mode==='grading')document.getElementById('filter').value='not-rejected';
  FOCUS=0;FULL=false;document.getElementById('light').classList.remove('open');
  load();
  if(mode==='grading')scheduleTunePreview(150);
}
async function setMode(mode){
  clearTimeout(TUNE_PREVIEW_TIMER);
  if(mode==='library'){
    const month=(document.getElementById('lib-month')?.value||'').trim();
    const loose=ACTIVE_TAB&&ACTIVE_TAB.kind==='loose'&&ACTIVE_TAB.month===month;
    await openMonthTab(month,loose);
    return;
  }
  if(mode==='onthisday'){
    await openOtdTab((document.getElementById('otd-day')?.value||'').trim()||todayMd());
    return;
  }
  const pane=mode==='grading'?'grade':mode==='export'?'export':'cull';
  setPane(pane);
  const tab=activeTab();
  if(tab&&tab.kind==='session'&&tab.path===SESS){
    if(MODE!==mode)applySessionMode(mode);
  }else if(SESS){
    openSessionTab(SESS);
    if(MODE!==mode)applySessionMode(mode);
  }else{
    MODE=mode;
  }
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
  if(['grade','meta','clear-tags','export'].includes(op)){
    const t=activeTab();
    if(t&&t.kind!=='session'){setProgress('That applies to a shoot — open a shoot tab first');return;}
  }
  if(op==='meta'&&!GRADE_SELECTED.size){setProgress('Select images with [x] before applying metadata');return;}
  const btns=[...document.querySelectorAll('#right-rail button, header button')];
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
async function createShootFromSelected(nameOverride){
  const stems=selectedStems();
  if(!stems.length){setProgress('Select photos with [x] first');return;}
  const name=(nameOverride||'').trim()||prompt('Name this shoot (for example: reception):');
  if(!name)return;
  try{
    const result=await api('/api/create-shoot',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:SESS,stems,name})});
    await loadSessions();
    selectSession(result.path);GRADE_SELECTED.clear();PREVIEW_STEMS.clear();
    setProgress(`created shoot ${result.name} (${result.count} photos)`,1,1);
  }catch(e){setProgress('create shoot failed: '+e.message);}
}
document.getElementById('b-create-shoot').onclick=createShootFromSelected;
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
function largeUrlFor(f){const small=thumbUrlFor(f);return f.thumb_large||(f.links&&f.links.thumb_large)||(small+(small.includes('?')?'&':'?')+'edge=2560');}
function videoUrlFor(f){return f.video||('/api/video?source='+encodeURIComponent(f.source||'')+'&path='+encodeURIComponent(f.relative_path||''));}
function fmtSize(n){if(!n)return 'size unknown';if(n>=1048576)return (n/1048576).toFixed(1)+' MB';return Math.round(n/1024)+' KB';}
function openCatModal(card){
  const img=document.getElementById('cat-modal-img');
  const video=document.getElementById('cat-modal-video');
  if(card.dataset.kind==='video'){
    img.style.display='none';img.removeAttribute('src');
    video.style.display='block';
    video.src=card.dataset.video||videoUrlFor({source:card.dataset.source,relative_path:card.dataset.path});
    if(video.play)video.play().catch(()=>{});
  }else{
    video.pause();video.removeAttribute('src');if(video.load)video.load();video.style.display='none';
    img.style.display='block';img.src=card.dataset.large;
  }
  document.getElementById('cat-modal-meta').innerHTML='<b>'+escapeHtml(card.dataset.name)+'</b><br>captured '+escapeHtml(card.dataset.dt||'unknown')+' · '+escapeHtml(card.dataset.source||'')+' · '+fmtSize(+card.dataset.size)+'<br>folder '+escapeHtml(card.dataset.folder||'—');
  document.getElementById('cat-modal').classList.add('open');
}
function closeCatModal(){
  const video=document.getElementById('cat-modal-video');
  if(video){video.pause();video.removeAttribute('src');if(video.load)video.load();}
  document.getElementById('cat-modal').classList.remove('open');
}
// --- GSD-346: duplicate twins view + per-copy keep/delete marks ---
const DM={file:null};
function fmtGB(n){if(n>=1073741824)return (n/1073741824).toFixed(2)+' GB';return fmtSize(n);}
function dupeCounts(q){if(!q)return '';return ` · shown ${Number(q.files).toLocaleString()} · ${fmtGB(q.bytes)}`;}
function openDupes(ev,card){
  if(ev)ev.stopPropagation();
  closeCatModal();
  dmLoad(card.dataset.source,card.dataset.path);
}
async function dmLoad(source,rel){
  document.getElementById('dupe-modal').classList.add('open');
  document.getElementById('dm-title').textContent='duplicates — '+(rel.split('/').pop()||rel);
  document.getElementById('dm-status').textContent='finding twins…';
  document.getElementById('dm-twins').innerHTML='';
  document.getElementById('dm-summary').textContent='';
  try{
    DM.file=await api('/api/dupes-of?source='+encodeURIComponent(source)+'&path='+encodeURIComponent(rel));
    dmRender();
  }catch(e){document.getElementById('dm-status').textContent='failed: '+e.message;}
}
function dmRender(){
  const d=DM.file;const twins=d.twins||[];
  document.getElementById('dm-summary').textContent=d.no_fingerprint
    ?'this file has no fingerprint yet — the hash pass has not covered it'
    :`${twins.length} identical copies · queueing all but the keeper reclaims ${fmtGB(d.reclaimable_bytes||0)}`;
  document.getElementById('dm-twins').innerHTML=twins.map(t=>`<div class="dm-row${t.is_query_file?' is-query':''}${t.dupe_action==='delete'?' mark-delete':t.dupe_action==='keep'?' mark-keep':''}" data-src="${escAttr(t.source)}" data-path="${escAttr(t.relative_path)}">
    ${t.suggested_keeper?'<span class="dm-keeper">keeper</span>':''}
    <span class="dm-path" title="${escAttr(t.source+':'+t.relative_path)}">${escHtml(t.source)}: ${escHtml(t.relative_path)}</span>
    ${t.cull_state?`<span class="dm-size">${escHtml(t.cull_state)}</span>`:''}
    <span class="dm-size">${fmtSize(t.size_bytes)}</span>
    <button onclick="dupeMark(this,'keep')">keep</button>
    <button onclick="dupeMark(this,'delete')">mark delete</button>
    ${t.dupe_action?'<button onclick="dupeMark(this,\\'clear\\')">clear</button>':''}
  </div>`).join('');
  document.getElementById('dm-keep-others').style.display=(twins.length>1&&!d.no_fingerprint)?'':'none';
  const qn=twins.filter(t=>t.dupe_action==='delete').length, kn=twins.filter(t=>t.dupe_action==='keep').length;
  document.getElementById('dm-status').textContent=(qn||kn)?`${twins.length} copies · ${qn} queued · ${kn} staying · ${twins.length-qn-kn} undecided`:'';
}
async function dupeMark(btn,action){
  const row=btn.closest('.dm-row');
  if(action==='delete'){
    const survivors=((DM.file&&DM.file.twins)||[]).filter(t=>t.dupe_action!=='delete');
    if(survivors.length<=1&&!confirm('This is the ONLY remaining copy of this file. Queueing it deletes the footage everywhere — nothing keeps it. Queue it anyway?'))return;
  }
  try{
    await api('/api/dupe-mark',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({source:row.dataset.src,path:row.dataset.path,action})});
    const t=(DM.file.twins||[]).find(x=>x.source===row.dataset.src&&x.relative_path===row.dataset.path);
    if(t)t.dupe_action=action==='clear'?null:action;
    dmRender();
    if(MODE==='library')await loadLibrary(true);
    document.getElementById('dm-status').textContent=action==='delete'?'queued — this set is now hidden from the review grid':action==='keep'?'marked keep':'mark cleared';
  }catch(e){document.getElementById('dm-status').textContent='failed: '+e.message;}
}
async function dmKeepOthers(){
  const twins=(DM.file&&DM.file.twins)||[];
  const explicit=twins.filter(t=>t.dupe_action==='keep');
  const keepers=explicit.length?explicit:twins.filter(t=>t.suggested_keeper);
  if(!keepers.length)return;
  let queued=0;
  for(const t of twins){
    if(keepers.includes(t)||t.dupe_action==='delete')continue;
    try{
      await api('/api/dupe-mark',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({source:t.source,path:t.relative_path,action:'delete'})});
      t.dupe_action='delete';queued++;
    }catch(e){document.getElementById('dm-status').textContent='failed: '+e.message;break;}
  }
  dmRender();
  if(MODE==='library')await loadLibrary(true);
  document.getElementById('dm-status').textContent=`staying: ${keepers.map(k=>k.relative_path).join(', ')} · ${queued} queued`;
}
function closeDupes(){const b=document.getElementById('dupe-modal');if(b)b.classList.remove('open');}
// --- delete queue: review, build, sign, execute (GSD-346 → GSD-345) ---
let DQ=null, dqArmTimer=null, LIVE_DELETE_QUEUE={count:0,bytes:0};
async function refreshDeleteQueue(){
  const summary=document.getElementById('lib-delete-queue-summary');
  const list=document.getElementById('lib-delete-queue-list');
  const review=document.getElementById('lib-delete-queue-review');
  if(!summary||!list||!review)return;
  try{
    const q=await api('/api/dupe-export');
    const files=Array.isArray(q.files)?q.files:[];
    const count=Number(q.count||files.length);
    const bytes=Number(q.reclaim_bytes||0);
    LIVE_DELETE_QUEUE={count,bytes,files};
    summary.textContent=count
      ?`${count.toLocaleString()} file${count===1?'':'s'} queued · ${fmtGB(bytes)} reclaimable`
      :'No files marked for deletion';
    list.innerHTML=files.length?files.map(f=>`<div class="lib-queue-row" title="${escHtml(f.source+':'+f.relative_path)}"><span class="lib-queue-path">${escHtml(f.relative_path)}</span><span class="lib-queue-size">${fmtSize(Number(f.size_bytes)||0)}</span></div>`).join('')
      :'<p class="lib-queue-empty">Mark duplicate copies for deletion to add them here.</p>';
    review.disabled=count===0;
    if(DQ&&document.getElementById('dq-modal').classList.contains('open'))dqRender();
  }catch(e){
    LIVE_DELETE_QUEUE={count:0,bytes:0,files:[]};
    summary.textContent='Delete queue could not be loaded';
    list.innerHTML=`<p class="lib-queue-empty">${escHtml(e.message||String(e))}</p>`;
    review.disabled=true;
    if(DQ&&document.getElementById('dq-modal').classList.contains('open'))dqRender();
  }
}
function openDq(){document.getElementById('dq-modal').classList.add('open');dqRefresh('');}
function closeDq(){document.getElementById('dq-modal').classList.remove('open');dqDisarm();}
async function dqRefresh(msg){
  try{const d=await api('/api/reclaim/state');DQ=d.status;dqRender();if(msg)document.getElementById('dq-msg').textContent=msg;}
  catch(e){dqErr(e);}
}
function dqDisarm(){const b=document.getElementById('dq-delete');b.textContent='delete now';b.dataset.armed='';if(dqArmTimer){clearTimeout(dqArmTimer);dqArmTimer=null;}}
function dqErr(e){
  let m=e&&e.message?String(e.message):String(e);
  try{const j=JSON.parse(m);m=j.error||m;}catch(_){}
  m=m.replace(/<[^>]*>/g,' ').replace(/\\s+/g,' ').trim();
  document.getElementById('dq-msg').textContent='failed: '+m.slice(0,200);
}
function dqRender(){
  const s=DQ||{exists:false};
  const t=s.totals||{copies:0,bytes:0,groups:0};
  const st=document.getElementById('dq-status');
  if(s.executed){
    const r=s.result||{};
    const queued=Number(LIVE_DELETE_QUEUE.count||0);
    st.textContent=`executed: ${r.files_deleted!=null?r.files_deleted:'?'} deleted · freed ${fmtGB(r.bytes_freed||0)} · receipt saved${queued?` · ${queued} new file(s) queued — build a fresh list`:''}`;
  }else if(s.approved){
    st.textContent=`signed by ${s.approval.approver} · ${String(s.approval.approved_at||'').slice(0,16)} · ${t.copies} files · ${fmtGB(t.bytes)} — ready to delete`;
  }else if(s.exists){
    st.textContent=`list ready · ${t.copies} files · ${fmtGB(t.bytes)} · ${t.groups||0} set(s) — needs approval`;
  }else{
    st.textContent='no delete list yet — queue copies with ⧉ in the grid, then build the list';
  }
  const groups={};
  (s.entries||[]).forEach(e=>{(groups[e.sha256]=groups[e.sha256]||{keeper:e.keeper,rows:[]}).rows.push(e);});
  let rows='';
  Object.entries(groups).forEach(([sha,g])=>{
    rows+=`<tr><td class="dq-keeper">✓ keep · ${escHtml((g.keeper&&g.keeper.relative_path)||'?')}</td><td></td><td>${escHtml(sha.slice(0,10))}</td></tr>`;
    g.rows.forEach(r=>{rows+=`<tr><td class="dq-queued">✕ delete · ${escHtml(r.relative_path)}</td><td>${fmtSize(r.size_bytes)}</td><td></td></tr>`;});
  });
  (s.blocked_sets||[]).forEach(b=>{rows+=`<tr><td colspan="3" class="dq-blocked">⚠ blocked ${escHtml(String(b.sha256||'').slice(0,10))}: ${escHtml(b.reason||'')}</td></tr>`;});
  document.getElementById('dq-body').innerHTML=`<table class="dq-table">${rows||'<tr><td class="cnote">nothing queued</td></tr>'}</table>`;
  document.getElementById('dq-build').disabled=Number(LIVE_DELETE_QUEUE.count||0)===0||(!!s.approved&&!s.executed);
  document.getElementById('dq-approve').disabled=!(s.exists&&!s.approved&&!s.executed);
  document.getElementById('dq-delete').disabled=!(s.approved&&!s.executed);
  dqDisarm();
}
function dqBuild(){
  api('/api/reclaim/manifest',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})
    .then(d=>{DQ=d.status;dqRender();document.getElementById('dq-msg').textContent='list built';})
    .catch(dqErr);
}
function dqApprove(){
  api('/api/reclaim/approve',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({approver:'JD',note:document.getElementById('dq-note').value})})
    .then(d=>{DQ=d.status;dqRender();dqRefresh('signed ✔');})
    .catch(dqErr);
}
function dqDelete(){
  const b=document.getElementById('dq-delete');
  if(b.dataset.armed!=='1'){
    b.dataset.armed='1';
    b.textContent=`really delete ${(DQ&&DQ.totals&&DQ.totals.copies)||0} files (${fmtGB((DQ&&DQ.totals&&DQ.totals.bytes)||0)})?`;
    dqArmTimer=setTimeout(dqDisarm,6000);return;
  }
  b.disabled=true;
  api('/api/reclaim/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:'DELETE'})})
    .then(async d=>{
      DQ=d.status;dqRender();
      const r=d.result||{},rec=d.record;
      const tail=d.record_error?` · catalog record failed: ${d.record_error}`:(rec?` · catalog recorded ${rec.marked} row(s)`:'');
      const message=`deleted ${r.files_deleted||0} · freed ${fmtGB(r.bytes_freed||0)}${tail}`;
      const complete=Number(r.files_deleted||0)===Number(r.copies||0)
        &&Number(r.files_missing||0)===0&&Number(r.files_size_mismatch||0)===0
        &&Number(r.files_refused||0)===0&&!(r.errors||[]).length
        &&!d.record_error&&!!(rec&&rec.matches_result);
      if(MODE==='library')await loadLibrary(true);else await refreshDeleteQueue();
      if(complete){
        const status=document.getElementById('cat-status');
        if(status)status.textContent=message;
        closeDq();
      }else{
        document.getElementById('dq-msg').textContent=message+' · review the result before closing';
      }
    })
    .catch(e=>{dqErr(e);b.disabled=false;});
}
document.getElementById('dq-close').onclick=closeDq;
document.getElementById('dq-build').onclick=dqBuild;
document.getElementById('dq-approve').onclick=dqApprove;
document.getElementById('dq-delete').onclick=dqDelete;
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeCatModal();});
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeDupes();});
function dupeBadge(f){
  const n=Number(f.dupes||1);
  if(!(n>1))return '';
  const bytes=n>1?(f.reclaim_bytes||((Number(f.size_bytes)||0)*(n-1))):0;
  const mark=f.dupe_action==='delete'?'del':(f.dupe_action==='keep'?'kept':'');
  return `<span class="fbadge dupe ${mark}" title="${n} identical copies · freeing this one reclaims ${fmtSize(bytes)}${mark?' · marked '+f.dupe_action:''}">⧉ ${n}×${mark?' · '+mark:''}</span>`;
}
function catCard(f,extra){
  const st=f.cull_state||'';
  const small=thumbUrlFor(f), big=largeUrlFor(f);
  const video=f.frame_class==='video';
  const img=`<img class="cthumb" loading="lazy" src="${escapeHtml(small)}" alt="${escapeHtml(f.filename||f.relative_path||'')}" onclick="openCatModal(this.closest('.ccard'))">`;
  const thumbHtml=video?`<div class="cthumb-wrap">${img}<span class="fplay">▶</span></div>`:img;
  return `<article class="ccard ${st}" data-source="${escapeHtml(f.source||'')}" data-path="${escapeHtml(f.relative_path||'')}" data-large="${escapeHtml(big)}" data-name="${escapeHtml(f.filename||f.relative_path||'')}" data-dt="${escapeHtml(f.dt||'')}" data-size="${escapeHtml(f.size_bytes||0)}" data-folder="${escapeHtml(f.folder||'')}"${video?` data-kind="video" data-video="${escapeHtml(videoUrlFor(f))}"`:''}>
    ${thumbHtml}
    <div class="cbadges"><span class="cstate ${st}">${escapeHtml(st||'unmarked')}</span><span style="color:#888;font-weight:400;letter-spacing:0;text-transform:none">${escapeHtml((f.dt||'').slice(11,16))}</span>${dupeBadge(f)}</div>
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
  if(f.frame_class==='video')return {cls:'video',text:'video'};
  if(f.session_ref)return {cls:'session',text:'in_session'};
  if(f.date_trusted===false)return {cls:'needs',text:'needs_date_fix'};
  return {cls:'',text:'backlog'};
}
function filmCard(f,n){
  const st=f.cull_state||'';
  const small=thumbUrlFor(f), big=largeUrlFor(f);
  const badge=libBadge(f);
  const soft=f.looks_soft?`<span class="fbadge soft" title="sharpness ${escapeHtml(String(f.sharpness??''))} is under the soft line">looks soft</span>`:'';
  const name=escapeHtml(f.filename||f.relative_path||'');
  const selected=(typeof LIB_SELECTED!=='undefined')&&LIB_SELECTED.has(f.relative_path);
  const video=f.frame_class==='video';
  return `<article class="fcard ${escapeHtml(st)}${selected?' selected':''}" data-n="${n}" data-source="${escapeHtml(f.source||'')}" data-path="${escapeHtml(f.relative_path||'')}" data-large="${escapeHtml(big)}" data-name="${name}" data-dt="${escapeHtml(f.dt||'')}" data-size="${escapeHtml(f.size_bytes||0)}" data-folder="${escapeHtml(f.folder||'')}" data-session="${escapeHtml(f.session_ref||'')}" data-trusted="${f.date_trusted===false?'0':'1'}"${video?` data-kind="video" data-video="${escapeHtml(videoUrlFor(f))}"`:''}>
    <div class="fthumb"><img loading="lazy" src="${escapeHtml(small)}" alt="${name}" onclick="libCardClick(event,this.closest('.fcard'))">${video?'<span class="fplay">▶</span>':''}<span class="fbadge ${badge.cls}">${badge.text}</span>${soft}${dupeBadge(f)}
      <div class="cacts"><button onclick="markCatCard(this,'keep',event)">keep</button><button onclick="markCatCard(this,'reject',event)">reject</button><button onclick="markCatCard(this,'clear',event)">clear</button>${Number(f.dupes||1)>1?'<button onclick="openDupes(event,this.closest(\\'.fcard\\'))">duplicates</button>':''}</div>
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
    const b=state==='keep'?{cls:'keep',text:'keep'}:state==='reject'?{cls:'reject',text:'reject'}:libBadge({cull_state:'',frame_class:card.dataset.kind==='video'?'video':'',session_ref:card.dataset.session,date_trusted:card.dataset.trusted!=='0'});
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
    if(st)st.textContent='marked '+(d.cull_state||'unmarked')+' — '+String(d.relative_path||'').split('/').pop()+(Number(d.rippled_twins||0)>0?` · ${d.rippled_twins} identical cop${d.rippled_twins===1?'y was':'ies were'} also rejected`:'');
    if(Number(d.rippled_twins||0)>0&&MODE==='library')loadLibrary(true);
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
  const so=document.getElementById('lib-sort').value;if(so&&so!=='date')p.set('sort',so);
  if(document.getElementById('lib-dupes').checked)p.set('dupes','1');
  const ds=document.getElementById('lib-dupe-state').value;if(ds&&ds!=='all')p.set('dupe_state',ds);
  if(LIB_NO_SESSION||LIB_HIDE)p.set('no_session','1');
  p.set('page',String(page));p.set('page_size','60');
  return p;
}
async function loadLibrary(reset){
  if(reset){CAT_PAGE=1;CAT_DONE=false;CAT_LOCK=false;LIB_FRAMES=[];document.getElementById('cat-grid').innerHTML='<div class="film-list" id="lib-grid"></div>';refreshDeleteQueue();}
  if(CAT_LOCK||CAT_DONE)return;
  CAT_LOCK=true;
  const grid=document.getElementById('lib-grid');
  try{
    const d=await api('/api/library?'+libQuery(CAT_PAGE).toString());
    if(!d.initialized){document.getElementById('cat-grid').innerHTML='<div class="cnote">catalog not initialized — run photo catalog init</div>';document.getElementById('cat-counts').textContent='';return;}
    LIB_ROOTS=(d.roots&&typeof d.roots==='object')?d.roots:(LIB_ROOTS||{});
    LIB_CURRENT_PAGE=d.page||CAT_PAGE;
    const c=d.counts||{};
    const anyDupe=document.getElementById('lib-dupes').checked||document.getElementById('lib-dupe-state').value!=='all';
    document.getElementById('cat-counts').textContent=`${Number(d.total).toLocaleString()} scanned · ${Number(c.unmarked||0).toLocaleString()} unmarked · ${Number(c.keep||0).toLocaleString()} keep · ${Number(c.reject||0).toLocaleString()} reject · ${d.frames.length} on page`+(anyDupe?dupeCounts(d.dupe_queue):'');
    const visible=d.frames;
    visible.forEach(f=>{if(!LIB_FRAMES.some(x=>x.source===f.source&&x.relative_path===f.relative_path))LIB_FRAMES.push(f);});
    grid.insertAdjacentHTML('beforeend',libFilmStrips(visible));
    grid.querySelectorAll('.fcard').forEach(card=>{const f=visible.find(x=>x.relative_path===card.dataset.path);if(f&&LIB_SELECTED.has(f.relative_path))card.classList.add('selected');});
    if(!d.has_more){CAT_DONE=true;if(d.total)grid.insertAdjacentHTML('beforeend','<div class="cnote">end of results · showing '+grid.querySelectorAll('.fcard').length+' of '+Number(d.total).toLocaleString()+'</div>');}
    CAT_PAGE=d.page+1;
    document.getElementById('cat-status').textContent=d.total?`showing ${grid.querySelectorAll('.fcard').length} of ${Number(d.total).toLocaleString()} · page ${LIB_CURRENT_PAGE}`:'no frames match those filters';
    updateSzFromLibrary();
    if(PALETTE_OPEN)renderPalette();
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
    CAL_SELECTED_MD=d.month_day;
    updateOtdCaption(d.month_day);
    renderCalendar();
  }catch(e){document.getElementById('cat-status').textContent='on this day failed: '+e.message;}
}
document.getElementById('lib-search').onclick=()=>loadLibrary(true);
document.getElementById('dm-close').onclick=closeDupes;
document.getElementById('dm-keep-others').onclick=dmKeepOthers;
['lib-month','lib-md','lib-name'].forEach(id=>document.getElementById(id).addEventListener('keydown',e=>{if(e.key==='Enter')loadLibrary(true);}));
document.getElementById('lib-format').onchange=()=>loadLibrary(true);
document.getElementById('lib-state').onchange=()=>loadLibrary(true);
document.getElementById('lib-sort').onchange=()=>loadLibrary(true);
document.getElementById('otd-go').onclick=()=>openOtdTab((document.getElementById('otd-day').value||'').trim());
document.getElementById('otd-day').addEventListener('keydown',e=>{if(e.key==='Enter')openOtdTab((document.getElementById('otd-day').value||'').trim());});
if('IntersectionObserver' in window){
  CAT_OBS=new IntersectionObserver(entries=>{if(entries.some(en=>en.isIntersecting)&&MODE==='library')loadLibrary(false);},{rootMargin:'300px'});
  CAT_OBS.observe(document.getElementById('cat-sentinel'));
}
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
  if(handlePaletteKey(e))return;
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
  {const t=activeTab();if(t&&t.kind!=='session'){setProgress('Deleting rejected applies to a shoot — open a shoot tab first');return;}}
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
    const btns=[...document.querySelectorAll('#right-rail button, header button')];btns.forEach(b=>b.disabled=true);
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
// --- GSD-329 library chrome: ribbon rail, catalog tree, shoot tabs, calendar + sessionize rail, command palette ---
let LIB_FRAMES=[], LIB_ROOTS={}, LIB_SELECTED=new Set(), LIB_ANCHOR=null, LIB_HIDE=false, LIB_CURRENT_PAGE=1;
let CAT_MONTHS=[], TREE_OPEN={}, DAY_COUNTS={}, CAL_YEAR=null, CAL_MONTH=null, CAL_SELECTED_MD='';
let PALETTE_OPEN=false, PALETTE_ITEMS=[], PALETTE_INDEX=0;
const SZ={parent:'',source:'',prefix:'',frames:[],cuts:new Set([0]),names:{},anchor:null,selStart:0,selEnd:0,mode:'copied',jobKey:null,timer:null,visiblePaths:new Set()};
const SZ_DEFAULT_NAMES=['alpha','bravo','charlie','delta','echo','foxtrot','golf','hotel','india','juliet','kilo','lima','mike','november','oscar','papa'];
const MONTH_NAMES=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
function activeTab(){return ACTIVE_TAB;}
function persistSidebarState(){
  try{localStorage.setItem(SIDEBAR_LS_KEY,JSON.stringify({tabs:OPEN_TABS,active:ACTIVE_TAB?ACTIVE_TAB.key:null,pane:PANE,treeOpen:TREE_OPEN}));}catch(e){}
}
function restoreSidebarState(){
  let raw=null;try{raw=localStorage.getItem(SIDEBAR_LS_KEY);}catch(e){}
  if(!raw)return;
  try{
    const d=JSON.parse(raw);
    if(Array.isArray(d.tabs))OPEN_TABS=d.tabs.filter(t=>t&&t.key&&t.kind);
    if(PANES.includes(d.pane))PANE=d.pane;
    if(d.treeOpen&&typeof d.treeOpen==='object')TREE_OPEN=d.treeOpen;
    ACTIVE_TAB=OPEN_TABS.find(t=>t.key===d.active)||OPEN_TABS[0]||null;
  }catch(e){}
}
function sessionTabFor(path){
  const s=(SESSIONS||[]).find(x=>x.path===path);
  const label=s?`${s.date}-${s.name}`:String(path).split('/').filter(Boolean).pop()||path;
  return {key:'session:'+path,kind:'session',path,label};
}
function openTab(tab){
  const existing=OPEN_TABS.find(t=>t.key===tab.key);
  if(existing)Object.assign(existing,tab);else OPEN_TABS.push(tab);
  return activateTab(existing||tab);
}
function openSessionTab(path){if(path)return openTab(sessionTabFor(path));}
function openMonthTab(month,loose){
  month=(month||'').trim();
  if(!month)return openTab({key:'library',kind:'month',month:'',label:'library'});
  if(loose)return openTab({key:'loose:'+month,kind:'loose',month,label:month+' · not in a shoot'});
  return openTab({key:'month:'+month,kind:'month',month,label:month});
}
function openOtdTab(md){
  if(!/^\\d{2}-\\d{2}$/.test(md||''))md=todayMd();
  return openTab({key:'otd:'+md,kind:'otd',md,label:'on this day '+md});
}
function closeTab(key){
  const idx=OPEN_TABS.findIndex(t=>t.key===key);if(idx<0)return;
  const wasActive=ACTIVE_TAB&&ACTIVE_TAB.key===key;
  OPEN_TABS.splice(idx,1);
  if(wasActive){
    const fallback=OPEN_TABS[idx]||OPEN_TABS[idx-1]||null;
    if(fallback){activateTab(fallback);return;}
    ACTIVE_TAB=null;
  }
  persistSidebarState();renderTabs();renderCatalogTree();renderPaneChrome();
  if(!ACTIVE_TAB){
    document.getElementById('grid').style.display='none';
    document.getElementById('cat-panel').style.display='none';
    document.getElementById('pills').innerHTML='';
    document.getElementById('bar').textContent='open a shoot or month from the left tree';
  }
}
function pruneSessionTabs(){
  if(!SESSIONS.length)return;
  const paths=new Set(SESSIONS.map(s=>s.path));
  OPEN_TABS=OPEN_TABS.filter(t=>t.kind!=='session'||paths.has(t.path));
  if(ACTIVE_TAB&&!OPEN_TABS.some(t=>t.key===ACTIVE_TAB.key))ACTIVE_TAB=OPEN_TABS[0]||null;
}
function findSessionsByName(q){
  const needle=String(q||'').trim().toLowerCase();
  if(!needle)return [];
  return (SESSIONS||[]).filter(s=>String(s.name||'').toLowerCase().includes(needle));
}
function expandTreeToMonth(monthKey){
  if(!monthKey||!/^\\d{4}-\\d{2}$/.test(monthKey))return;
  const y=monthKey.slice(0,4);
  TREE_OPEN[(Math.floor(Number(y)/10)*10)+'s']=true;
  TREE_OPEN[y]=true;
  TREE_OPEN['m:'+monthKey]=true;
}
function activateTab(tab){
  let pending=null;
  ACTIVE_TAB=tab;
  // Always reveal the active tab's branch in the left tree, even when the
  // session's capture month differs from the folder month being browsed.
  const revealMonth=tab.kind==='session'
    ? String(((SESSIONS||[]).find(x=>x.path===tab.path)||{}).date||'').slice(0,7)
    : (tab.month||'');
  expandTreeToMonth(revealMonth);
  persistSidebarState();renderTabs();renderCatalogTree();
  const grid=document.getElementById('grid'),cat=document.getElementById('cat-panel');
  document.getElementById('light').classList.remove('open');
  if(tab.kind==='session'){
    SESS=tab.path;FOCUS=0;GRADE_SELECTED.clear();PREVIEW_STEMS.clear();SELECT_ANCHOR=0;
    const mapped=PANE_TO_MODE[PANE];
    MODE=mapped||(['proofs','grading','export'].includes(MODE)?MODE:'proofs');
    VIEW=MODE==='proofs'?'proofs':MODE==='grading'?'grading':document.getElementById('export-view').value;
    if(MODE==='grading')document.getElementById('filter').value='not-rejected';
    cat.style.display='none';grid.style.display='';
    pending=load();loadTune();
  }else if(tab.kind==='month'||tab.kind==='loose'){
    MODE='library';LIB_NO_SESSION=tab.kind==='loose';
    const hide=document.getElementById('lib-hide-session');if(hide)hide.checked=LIB_NO_SESSION;LIB_HIDE=LIB_NO_SESSION;
    document.getElementById('lib-month').value=tab.month||'';
    document.getElementById('lib-md').value='';
    document.getElementById('lib-name').value='';
    document.getElementById('cat-title').textContent=tab.kind==='loose'?`not in a shoot — ${tab.month}`:(tab.month?`library — ${tab.month}`:'library');
    grid.style.display='none';cat.style.display='block';
    if(tab.month)CAL_SELECTED_MD=tab.month.slice(5,7)+'-01';
    pending=loadLibrary(true);
  }else if(tab.kind==='otd'){
    MODE='onthisday';CAL_SELECTED_MD=tab.md;
    document.getElementById('otd-day').value=tab.md;
    document.getElementById('cat-title').textContent='on this day';
    grid.style.display='none';cat.style.display='block';
    pending=loadOtd(true);
  }
  renderPaneChrome();
  return pending;
}
function tabTitle(t){return t.kind==='session'?t.path:t.label;}
function renderTabs(){
  const box=document.getElementById('shoot-tabs');
  if(!box)return;
  box.innerHTML=OPEN_TABS.map(t=>`<span class="shoot-tab${ACTIVE_TAB&&t.key===ACTIVE_TAB.key?' active':''}" data-key="${escAttr(t.key)}" title="${escAttr(tabTitle(t))}"><button type="button" class="tab-main" data-tab="${escAttr(t.key)}">${escHtml(t.label||t.key)}</button><button type="button" class="tab-close" data-close="${escAttr(t.key)}" aria-label="close ${escAttr(t.label||t.key)}">×</button></span>`).join('')||'<span class="tab-empty">no open tabs</span>';
  box.querySelectorAll('.tab-main').forEach(b=>b.onclick=()=>{const t=OPEN_TABS.find(x=>x.key===b.dataset.tab);if(t)activateTab(t);});
  box.querySelectorAll('.tab-close').forEach(b=>b.onclick=e=>{e.stopPropagation();closeTab(b.dataset.close);});
  const active=box.querySelector('.shoot-tab.active');
  if(active)active.scrollIntoView({block:'nearest',inline:'nearest'});
}
function renderShootTabs(){renderTabs();}
function setPane(pane){
  if(!PANES.includes(pane))pane='cull';
  PANE=pane;persistSidebarState();renderPaneChrome();
  const tab=activeTab();const m=PANE_TO_MODE[pane];
  if(tab&&tab.kind==='session'&&m&&MODE!==m)applySessionMode(m);
}
function renderPaneChrome(){
  document.querySelectorAll('#pane-icons .pane-icon').forEach(b=>b.classList.toggle('active',b.dataset.pane===PANE));
  PANES.forEach(p=>{const el=document.getElementById('pane-'+p);if(el)el.classList.toggle('active',p===PANE);});
  const tab=activeTab();const isSession=!!tab&&tab.kind==='session';
  const isLibrary=!!tab&&(tab.kind==='month'||tab.kind==='loose');
  const setDisplay=(id,show)=>{const el=document.getElementById(id);if(el)el.style.display=show?'':'none';};
  setDisplay('cull-session-controls',isSession);
  setDisplay('cull-library-controls',isLibrary);
  setDisplay('note-cull',!isSession&&!isLibrary);
  setDisplay('note-grade',!isSession);
  setDisplay('note-tag',!isSession);
  setDisplay('note-export',!isSession);
  const map=document.getElementById('map-panel');
  if(map&&!(isSession&&PANE==='tag'))map.style.display='none';
}
function defaultMonthKey(){
  const now=new Date(),nowKey=`${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,'0')}`;
  const keys=(CAT_MONTHS||[]).map(m=>String(m.month||'').trim()).filter(k=>/^\\d{4}-\\d{1,2}$/.test(k)).sort();
  if(keys.includes(nowKey))return nowKey;
  const past=keys.filter(k=>k<=nowKey);
  return past[past.length-1]||keys[keys.length-1]||'';
}
function initTabs(){
  if(WANT_MD){openOtdTab(WANT_MD);return;}
  if(WANT_MODE==='onthisday'){openOtdTab((document.getElementById('otd-day')?.value||'').trim()||todayMd());return;}
  if(WANT_MODE==='library'){openMonthTab((document.getElementById('lib-month')?.value||'').trim(),false);return;}
  if(WANT_SESSION&&SESSIONS.some(s=>s.path===WANT_SESSION)){openSessionTab(WANT_SESSION);return;}
  if(ACTIVE_TAB){const t=OPEN_TABS.find(x=>x.key===ACTIVE_TAB.key);if(t){activateTab(t);return;}}
  if(OPEN_TABS.length){activateTab(OPEN_TABS[0]);return;}
  if(SESS){openSessionTab(SESS);return;}
  openMonthTab(defaultMonthKey(),false);
}
function monthLabel(y,m){return `${y}-${String(m).padStart(2,'0')}`;}
function renderCatalogTree(){
  const box=document.getElementById('catalog-tree');
  if(!box)return;
  const byMonth={};
  (CAT_MONTHS||[]).forEach(m=>{
    const key=String(m.month||'').trim();
    if(!/^\\d{4}-\\d{1,2}$/.test(key))return;
    byMonth[key]=Number(m.files||0);
  });
  const shootsByMonth={};
  (SESSIONS||[]).forEach(s=>{
    const key=String(s.date||'').slice(0,7);
    if(!/^\\d{4}-\\d{2}$/.test(key))return;
    (shootsByMonth[key]=shootsByMonth[key]||[]).push(s);
    if(byMonth[key]===undefined)byMonth[key]=0;
  });
  Object.values(shootsByMonth).forEach(list=>list.sort((a,b)=>String(a.date).localeCompare(String(b.date))||String(a.name).localeCompare(String(b.name))));
  const keys=Object.keys(byMonth).sort().reverse();
  const years={};
  keys.forEach(k=>{const y=k.slice(0,4);(years[y]=years[y]||[]).push(k);});
  const ykeys=Object.keys(years).sort().reverse();
  const decades={};
  ykeys.forEach(y=>{const d=(Math.floor(Number(y)/10)*10)+'s';(decades[d]=decades[d]||[]).push(y);});
  const nowD=new Date();
  const curDecade=Math.floor(nowD.getFullYear()/10)*10+'s';
  const curYear=String(nowD.getFullYear());
  // The active month comes from the active tab (its month, or its shoot's
  // month); with no tab it is the library filter, else this calendar month
  // when the catalog has it, else the newest catalog month not in the future.
  // Its decade and year start open so the tree never loads fully collapsed.
  const tab=activeTab();
  let active='';
  if(tab&&tab.kind==='session'){
    const s=(SESSIONS||[]).find(x=>x.path===tab.path);
    active=s?String(s.date).slice(0,7):'';
  }else if(tab&&(tab.kind==='month'||tab.kind==='loose')){
    active=tab.month||'';
  }
  if(!active){
    active=(document.getElementById('lib-month')?.value||'').trim();
    if(!/^\\d{4}-\\d{1,2}$/.test(active)){
      const nowKey=`${curYear}-${String(nowD.getMonth()+1).padStart(2,'0')}`;
      const latestPast=keys.find(k=>k<=nowKey);
      active=byMonth[nowKey]!==undefined?nowKey:(latestPast||keys[0]||'');
    }
  }
  const activeYear=active?active.slice(0,4):'';
  const activeDecade=activeYear?(Math.floor(Number(activeYear)/10)*10)+'s':'';
  let html='';
  Object.keys(decades).sort().reverse().forEach(dec=>{
    const open=TREE_OPEN[dec]!==undefined?TREE_OPEN[dec]:(dec===activeDecade||(!activeDecade&&dec===curDecade));
    const decTotal=decades[dec].reduce((n,y)=>n+years[y].reduce((a,k)=>a+byMonth[k],0),0);
    html+=`<button class="tree-row decade" data-decade="${escAttr(dec)}" data-open="${open?'1':'0'}"><span class="chev">${open?'⌄':'›'}</span><span class="tlabel">${escHtml(dec)}</span><span class="tcount">${decTotal.toLocaleString()}</span></button>`;
    if(!open)return;
    decades[dec].forEach(y=>{
      const yOpen=TREE_OPEN[y]!==undefined?TREE_OPEN[y]:(y===activeYear||(!activeYear&&y===curYear));
      const yTotal=years[y].reduce((a,k)=>a+byMonth[k],0);
      html+=`<button class="tree-row year" data-year="${escAttr(y)}" data-open="${yOpen?'1':'0'}"><span class="chev">${yOpen?'⌄':'›'}</span><span class="tlabel">${escHtml(y)}</span><span class="tcount">${yTotal.toLocaleString()}</span></button>`;
      if(!yOpen)return;
      years[y].forEach(k=>{
        const monthActive=k===active&&(!tab||(tab.kind==='month'&&tab.month===k));
        const activeCls=monthActive?' active':'';
        const mKey='m:'+k;
        const mOpen=TREE_OPEN[mKey]!==undefined?TREE_OPEN[mKey]:(k===active);
        html+=`<button class="tree-row month${activeCls}" data-month="${escAttr(k)}" data-open="${mOpen?'1':'0'}"><span class="chev">${mOpen?'⌄':'›'}</span><span class="tlabel">${escHtml(k)}</span><span class="tcount">${byMonth[k].toLocaleString()}</span></button>`;
        if(!mOpen)return;
        (shootsByMonth[k]||[]).forEach(s=>{
          const shootActive=!!tab&&tab.kind==='session'&&tab.path===s.path;
          html+=`<button class="tree-row shoot${shootActive?' active':''}" data-session="${escAttr(s.path)}" title="${escAttr(s.path)}"><span class="tlabel">${escHtml(s.date)} ${escHtml(s.name)}</span><span class="tcount">${Number(s.raw||0).toLocaleString()}</span></button>`;
        });
        if(byMonth[k]>0){
          const looseActive=!!tab&&tab.kind==='loose'&&tab.month===k;
          html+=`<button class="tree-row loose${looseActive?' active':''}" data-loose="${escAttr(k)}"><span class="tlabel">not in a shoot</span></button>`;
        }
      });
    });
  });
  box.innerHTML=html||'<div class="cnote">no catalog months yet</div>';
  box.querySelectorAll('.tree-row.decade').forEach(b=>b.onclick=()=>{
    const open=b.dataset.open!=='1';TREE_OPEN[b.dataset.decade]=open;persistSidebarState();renderCatalogTree();
  });
  box.querySelectorAll('.tree-row.year').forEach(b=>b.onclick=()=>{
    const open=b.dataset.open!=='1';TREE_OPEN[b.dataset.year]=open;persistSidebarState();renderCatalogTree();
  });
  box.querySelectorAll('.tree-row.month').forEach(b=>b.onclick=e=>{
    const month=b.dataset.month;
    if(e.target.closest('.chev')){
      TREE_OPEN['m:'+month]=b.dataset.open!=='1';persistSidebarState();renderCatalogTree();return;
    }
    openMonthTab(month,false);
  });
  box.querySelectorAll('.tree-row.shoot').forEach(b=>b.onclick=()=>openSessionTab(b.dataset.session));
  box.querySelectorAll('.tree-row.loose').forEach(b=>b.onclick=()=>openMonthTab(b.dataset.loose,true));
}
function escHtml(v){return String(v??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
function escAttr(v){return escHtml(v);}
async function loadCatalogMonths(){
  try{
    const d=await api('/api/months');
    CAT_MONTHS=d.months||[];
    renderCatalogTree();
  }catch(e){document.getElementById('catalog-tree').textContent='tree failed: '+e.message;}
}
function fmtDayCount(md){
  const c=DAY_COUNTS[md];
  if(!c||!c.files)return null;
  const first=c.first||c.last, last=c.last||c.first;
  const span=first&&last?(first===last?String(first):`${first}–${last}`):'unknown years';
  return `${Number(c.files).toLocaleString()} frame${c.files===1?'':'s'} (${span})`;
}
function updateOtdCaption(md){
  const el=document.getElementById('otd-caption');
  if(!el)return;
  const chosen=md||CAL_SELECTED_MD||todayMd();
  const [mm,dd]=chosen.split('-');
  const mon=MONTH_NAMES[Math.max(0,Math.min(11,Number(mm)-1))]||'';
  const count=fmtDayCount(chosen);
  el.textContent=`On this day — ${mon} ${Number(dd)} across all years · ${count||'0 frames'}`;
}
function renderCalendar(){
  const grid=document.getElementById('cal-grid');
  if(!grid)return;
  const now=new Date();
  if(CAL_YEAR===null)CAL_YEAR=now.getFullYear();
  if(CAL_MONTH===null)CAL_MONTH=now.getMonth();
  document.getElementById('cal-month').textContent=MONTH_NAMES[CAL_MONTH];
  document.getElementById('cal-year').textContent=String(CAL_YEAR);
  const first=new Date(CAL_YEAR,CAL_MONTH,1);
  let start=(first.getDay()+6)%7; // Monday-first grid
  const cells=[];
  for(let i=0;i<42;i++){
    const d=new Date(CAL_YEAR,CAL_MONTH,1-start+i);
    const out=d.getMonth()!==CAL_MONTH;
    const md=String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
    const isToday=d.getFullYear()===now.getFullYear()&&d.getMonth()===now.getMonth()&&d.getDate()===now.getDate();
    const has=(DAY_COUNTS[md]&&DAY_COUNTS[md].files>0);
    const cls=['cal-cell'];if(out)cls.push('out');if(isToday)cls.push('today');if(md===CAL_SELECTED_MD)cls.push('selected');
    cells.push(`<button class="${cls.join(' ')}" data-md="${md}" title="${md}${has?' · '+fmtDayCount(md):''}"><span>${d.getDate()}</span>${has?'<span class="cal-dot"></span>':''}</button>`);
  }
  grid.innerHTML=cells.join('');
  grid.querySelectorAll('.cal-cell').forEach(b=>b.onclick=()=>openOtdDate(b.dataset.md));
  updateOtdCaption(CAL_SELECTED_MD);
}
async function loadDayCounts(){
  try{
    const d=await api('/api/day-counts');
    DAY_COUNTS=d.days||{};
    renderCalendar();
    updateOtdCaption(CAL_SELECTED_MD);
  }catch(e){const el=document.getElementById('otd-caption');if(el)el.textContent='On this day — counts failed: '+e.message;}
}
function openOtdDate(md){
  if(!/^\\d{2}-\\d{2}$/.test(md))return;
  CAL_SELECTED_MD=md;
  document.getElementById('otd-day').value=md;
  updateOtdCaption(md);
  renderCalendar();
  openOtdTab(md);
}
// Library frame selection (shift/ctrl/meta click) feeds the sessionize panel.
function libCardClick(e,card){
  if(!card)return;
  if(e&&(e.shiftKey||e.ctrlKey||e.metaKey)){
    e.preventDefault();e.stopPropagation();
    const path=card.dataset.path;
    const frames=LIB_FRAMES;
    const idx=frames.findIndex(f=>f.relative_path===path);
    if(idx<0)return;
    if(e.shiftKey&&LIB_ANCHOR!==null){
      const a=frames.findIndex(f=>f.relative_path===LIB_ANCHOR);
      const from=Math.min(a,idx), to=Math.max(a,idx);
      for(let i=from;i<=to;i++)LIB_SELECTED.add(frames[i].relative_path);
    }else if(e.shiftKey&&LIB_ANCHOR===null){
      LIB_SELECTED.clear();LIB_SELECTED.add(path);LIB_ANCHOR=path;
    }else{
      if(LIB_SELECTED.has(path))LIB_SELECTED.delete(path);else LIB_SELECTED.add(path);
      LIB_ANCHOR=path;
    }
    document.querySelectorAll('#lib-grid .fcard').forEach(c=>{
      c.classList.toggle('selected',LIB_SELECTED.has(c.dataset.path));
    });
    if(PALETTE_OPEN)renderPalette();
    updateSzFromLibrary();
    return;
  }
  openCatModal(card);
}
function updateSzFromLibrary(){
  if(!SZ.frames.length)return;
  const selected=LIB_SELECTED.size?LIB_SELECTED:new Set(LIB_FRAMES.map(f=>f.relative_path));
  const idxs=[];
  SZ.frames.forEach((f,i)=>{if(selected.has(f.relative_path)||selected.has(f.name))idxs.push(i);});
  if(idxs.length){
    SZ.anchor=idxs[0];
    SZ.selStart=Math.min(...idxs);
    SZ.selEnd=Math.max(...idxs);
  }
  renderSz();
}
function szCutList(){return [...SZ.cuts].filter(c=>c>0&&c<SZ.frames.length).concat([0]).sort((a,b)=>a-b);}
function szRanges(){
  const cuts=szCutList();const out=[];
  for(let i=0;i<cuts.length;i++){
    const start=cuts[i], end=(i+1<cuts.length?cuts[i+1]:SZ.frames.length)-1;
    if(end<start)continue;
    out.push({start,end});
  }
  return out;
}
function szDefaultName(i){return i<SZ_DEFAULT_NAMES.length?SZ_DEFAULT_NAMES[i]:'range-'+(i+1);}
function szEnsureNames(){
  const starts=new Set(szRanges().map(r=>r.start));
  const next={};let n=0;
  for(const s of [...starts].sort((a,b)=>a-b)){next[s]=SZ.names[s]||szDefaultName(n);n++;}
  SZ.names=next;
}
function szStatus(text){const el=document.getElementById('sz-status');if(el)el.textContent=text||'';}
function szSpanText(first,last){
  if(!first||!last)return '—';
  const a=String(first.dt||'').replace('T',' ');
  const b=String(last.dt||'').replace('T',' ');
  if(a.slice(0,10)===b.slice(0,10))return a+' → '+b.slice(11,16);
  return a+' → '+b;
}
function renderSz(){
  szEnsureNames();
  const info=document.getElementById('sz-selinfo');
  if(info){
    if(SZ.anchor===null)info.textContent='click a photo, shift-click to select a range';
    else if(SZ.selStart===SZ.selEnd)info.textContent=`selected photo ${SZ.selStart+1}`;
    else info.textContent=`selected frames ${SZ.selStart+1}–${SZ.selEnd+1}`;
  }
  document.getElementById('sz-folder').textContent=SZ.parent||'';
  const box=document.getElementById('sz-ranges');
  if(box){
    const rs=szRanges();
    box.innerHTML=rs.map((r,idx)=>{
      const first=SZ.frames[r.start], last=SZ.frames[r.end];
      return `<div class="sz-range-row">
        <span class="ranks">#${idx+1} · frames ${r.start+1}–${r.end+1}</span>
        <input class="range-name" data-start="${r.start}" value="${escAttr(SZ.names[r.start]||'')}" aria-label="name for range ${idx+1}">
        <span class="rmeta">${r.end-r.start+1} photos · ${escHtml(szSpanText(first,last))}</span>
      </div>`;
    }).join('')||'<div class="rmeta" style="color:#7b8698">load a folder to see proposed ranges</div>';
    box.querySelectorAll('.range-name').forEach(inp=>{inp.oninput=()=>{SZ.names[+inp.dataset.start]=inp.value;};});
  }
  const btn=document.getElementById('sz-confirm');
  if(btn)btn.disabled=!SZ.frames.length;
  const footer=document.getElementById('sz-footer');
  if(footer)footer.textContent=SZ.frames.length?`${SZ.frames.length} frames · ${szRanges().length} ranges — rename each range, then confirm.`:'';
  document.querySelectorAll('#sessionize-panel .sz-mode').forEach(b=>b.classList.toggle('active',b.dataset.mode===SZ.mode));
}
async function szCreateNew(){
  const inp=document.getElementById('sz-new-name');
  const name=(inp.value||'').trim();
  if(!name){szStatus('enter a session name first');inp.focus();return;}
  const tab=activeTab();
  if(tab&&tab.kind==='session'){
    if(!GRADE_SELECTED.size){szStatus('select shots with [x] in the shoot first');return;}
    await createShootFromSelected(name);
    inp.value='';
    return;
  }
  if(MODE!=='library'){szStatus('open a month tab, select frames, then create the session here');return;}
  // Explicit selection is the input: exactly the selected frames, in
  // capture order — no folder listing and no contiguous range slice.
  const chosen=LIB_FRAMES.filter(f=>LIB_SELECTED.has(f.relative_path));
  if(!chosen.length){szStatus('select frames first — shift-click a range in this view, then create');return;}
  const sources=[...new Set(chosen.map(f=>f.source||''))];
  if(sources.length!==1){szStatus('selected frames span multiple sources — select within one source');return;}
  const btn=document.getElementById('sz-create-new');
  btn.disabled=true;
  try{
    szStatus(`creating session ${name} from ${chosen.length} selected frames…`);
    const d=await api('/api/sessionize',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({source:sources[0],paths:chosen.map(f=>f.relative_path),name,mode:SZ.mode})});
    SZ.jobKey=d.job;
    inp.value='';
    szPoll();
  }catch(e){
    szStatus('failed: '+e.message);
    btn.disabled=false;
  }
}
function _szSetFrames(d,selectedPaths){
  SZ.frames=d.frames||[];
  SZ.cuts=new Set([0,SZ.frames.length]);
  SZ.names={};
  (d.proposed||[]).forEach(p=>{SZ.cuts.add(p.start);SZ.names[p.start]=p.name;});
  SZ.anchor=null;SZ.selStart=0;SZ.selEnd=Math.max(0,SZ.frames.length-1);
  if(selectedPaths&&selectedPaths.size){
    const idxs=[];SZ.frames.forEach((f,i)=>{if(selectedPaths.has(f.relative_path)||selectedPaths.has(f.name))idxs.push(i);});
    if(idxs.length){SZ.anchor=idxs[0];SZ.selStart=Math.min(...idxs);SZ.selEnd=Math.max(...idxs);}
  }
  szStatus('');
  renderSz();
}
function _szLoadFailed(e){
  SZ.frames=[];SZ.cuts=new Set([0]);SZ.names={};SZ.anchor=null;
  renderSz();szStatus('load failed: '+e.message);
  return false;
}
async function szLoad(parent,selectedPaths){
  SZ.parent=parent;SZ.source='';SZ.prefix='';
  szStatus('reading…');
  try{
    const d=await api('/api/sessionize?path='+encodeURIComponent(parent));
    _szSetFrames(d,selectedPaths);
    return true;
  }catch(e){return _szLoadFailed(e);}
}
async function szLoadCatalog(source,prefix,selectedPaths){
  SZ.source=source;SZ.prefix=prefix;
  SZ.parent=`catalog ${source}${prefix?' · '+prefix:''}`;
  szStatus('reading…');
  try{
    const d=await api('/api/sessionize?source='+encodeURIComponent(source)+'&prefix='+encodeURIComponent(prefix));
    _szSetFrames(d,selectedPaths);
    return true;
  }catch(e){return _szLoadFailed(e);}
}
function szSessionizeBody(ranges){
  const body={mode:SZ.mode,ranges};
  if(SZ.source){body.source=SZ.source;body.prefix=SZ.prefix;}else{body.path=SZ.parent;}
  return body;
}
function commonLibraryScope(frames){
  if(!frames||!frames.length)return null;
  const sources=[...new Set(frames.map(f=>f.source||''))];
  if(sources.length!==1)return {error:'visible frames span multiple sources — pick one source'};
  const dirs=frames.map(f=>{const rel=String(f.relative_path||'');const i=rel.lastIndexOf('/');return i>=0?rel.slice(0,i):'';});
  let prefix=dirs[0];
  for(const d of dirs.slice(1)){
    while(prefix&&!d.startsWith(prefix)){const j=prefix.lastIndexOf('/');prefix=j>=0?prefix.slice(0,j):'';}
  }
  return {source:sources[0],prefix,selected:new Set(frames.map(f=>f.relative_path||f.name))};
}
async function runSessionizeVisible(){
  closePalette();
  if(MODE!=='library'||!LIB_FRAMES.length)await setMode('library');
  const visible=LIB_FRAMES.slice();
  if(!visible.length){szStatus('no visible library frames to sessionize');return null;}
  const chosen=LIB_SELECTED.size?visible.filter(f=>LIB_SELECTED.has(f.relative_path)):visible;
  const target=commonLibraryScope(chosen.length?chosen:visible);
  if(!target||target.error){szStatus((target&&target.error)||'no visible library frames to sessionize');return null;}
  const ok=await szLoadCatalog(target.source,target.prefix,target.selected);
  return ok?target:null;
}
function toggleHideInSession(){
  const box=document.getElementById('lib-hide-session');
  if(!box)return;
  const tab=activeTab();
  if(tab&&(tab.kind==='month'||tab.kind==='loose')){openMonthTab(tab.month,!LIB_NO_SESSION);return;}
  box.checked=!box.checked;
  LIB_HIDE=box.checked;
}
function paletteContext(){
  const label=({library:'Library',onthisday:'On This Day',proofs:'Proofs',grading:'Grading',export:'Export'}[MODE]||MODE);
  const page=LIB_CURRENT_PAGE||CAT_PAGE||1;
  const n=LIB_FRAMES.length||ITEMS.length;
  return `${label} · page ${page} · ${n} frames visible`;
}
function buildPaletteItems(){
  const items=[];
  items.push({group:'SESSIONIZE',id:'sessionize-visible',glyph:'✂',glyphColor:'#a8c4e4',title:'Sessionize visible frames…',keys:'⌘S',desc:'Split the frames visible in Library into named shoots. Split points are proposed from capture-time gaps over 90 minutes — rename each range in the sidebar, then confirm.',chips:['⌘','S'],meta:paletteContext(),note:'copied — new shoot (copy + verify)',run:()=>runSessionizeVisible()});
  items.push({group:'SESSIONIZE',id:'hide-in-session',glyph:'▦',title:'Hide in-session frames',keys:'',state:TEXT_HIDE_STATE(),desc:'Hide frames that already belong to a session in the Library view.',chips:[],meta:paletteContext(),note:`hide in-session is ${TEXT_HIDE_STATE()}`,run:()=>toggleHideInSession()});
  (SESSIONS||[]).slice(0,5).forEach((s,i)=>{
    items.push({group:'RECENT',id:'recent-'+i,glyph:'↺',title:`Go to proofs — ${s.date}-${s.name}`,keys:`⌘${i+1}`,desc:`Open the proofs view for ${s.date}-${s.name}.`,chips:['⌘',String(i+1)],meta:`${s.raw||0} raw files · ${s.path}`.replace(/^.*·\\s*/,''),note:'switches session and opens proofs',run:()=>{closePalette();setPane('cull');openSessionTab(s.path);}});
  });
  items.push({group:'DANGER ZONE',id:'delete-rejected',glyph:'×',glyphColor:'#e3a6ad',title:'Delete rejected frames…',keys:'⌘⇧⌫',desc:'Permanently delete rejected RAFs and their derived JPEGs for the current session. Uses the existing confirmation and cooling-off checks.',chips:['⌘','⇧','⌫'],meta:SESS?`Session · ${SESS}`:'no session selected',note:'keeps the existing confirmations and cooling-off rules',run:()=>{closePalette();document.getElementById('b-delete-rejected').click();}});
  return items;
}
function TEXT_HIDE_STATE(){return LIB_HIDE?'on':'off';}
function renderPalette(){
  const query=(document.getElementById('palette-input').value||'').trim().toLowerCase();
  const all=buildPaletteItems();
  PALETTE_ITEMS=all.filter(it=>{
    if(!query)return true;
    return (it.title+' '+it.group+' '+it.desc).toLowerCase().includes(query);
  });
  if(PALETTE_INDEX>=PALETTE_ITEMS.length)PALETTE_INDEX=Math.max(0,PALETTE_ITEMS.length-1);
  const list=document.getElementById('palette-list');
  let html='';let lastGroup='';
  PALETTE_ITEMS.forEach((it,idx)=>{
    if(it.group!==lastGroup){
      lastGroup=it.group;
      html+=`<div class="palette-group">${escHtml(it.group)}</div>`;
    }
    html+=`<button class="palette-item${idx===PALETTE_INDEX?' active':''}" role="option" data-idx="${idx}"><span class="p-glyph"${it.glyphColor?` style="color:${it.glyphColor}"`:''}>${escHtml(it.glyph)}</span><span class="p-label">${escHtml(it.title)}${it.state?` <span style="color:#6e788c">${escHtml(it.state)}</span>`:''}</span>${it.keys?`<span class="p-keys">${escHtml(it.keys)}</span>`:''}</button>`;
  });
  list.innerHTML=html||'<div class="cnote">no matching commands</div>';
  list.querySelectorAll('.palette-item').forEach(b=>{
    const idx=+b.dataset.idx;
    b.onmouseenter=()=>{if(PALETTE_INDEX!==idx){PALETTE_INDEX=idx;renderPalettePreview();}};
    b.onclick=()=>{PALETTE_INDEX=idx;runPalette();};
  });
  renderPalettePreview();
}
function renderPalettePreview(){
  const box=document.getElementById('palette-preview');
  const it=PALETTE_ITEMS[PALETTE_INDEX];
  if(!it){box.innerHTML='<div class="pv-meta">No command selected.</div>';return;}
  box.innerHTML=`<div class="pv-title">${escHtml(it.title)}</div>
    <div class="pv-desc">${escHtml(it.desc)}</div>
    ${it.chips&&it.chips.length?`<div class="pv-label">shortcut</div><div class="pv-chips">${it.chips.map(c=>`<span class="pv-chip">${escHtml(c)}</span>`).join('')}</div>`:''}
    <div class="pv-meta">${escHtml(it.meta)}</div>
    <div class="pv-meta">${escHtml(it.note)}</div>`;
}
function openPalette(){
  const overlay=document.getElementById('palette');
  if(!overlay)return;
  PALETTE_OPEN=true;PALETTE_INDEX=0;
  overlay.classList.add('open');overlay.setAttribute('aria-hidden','false');
  const inp=document.getElementById('palette-input');inp.value='';renderPalette();inp.focus();
}
function closePalette(){
  const overlay=document.getElementById('palette');
  if(!overlay)return;
  PALETTE_OPEN=false;overlay.classList.remove('open');overlay.setAttribute('aria-hidden','true');
}
function movePalette(d){
  if(!PALETTE_ITEMS.length)return;
  PALETTE_INDEX=(PALETTE_INDEX+d+PALETTE_ITEMS.length)%PALETTE_ITEMS.length;
  renderPalette();
  const active=document.querySelector('#palette-list .palette-item.active');
  if(active)active.scrollIntoView({block:'nearest'});
}
function runPalette(){
  const it=PALETTE_ITEMS[PALETTE_INDEX];
  if(!it)return;
  closePalette();
  it.run();
}
function handlePaletteKey(e){
  if((e.metaKey||e.ctrlKey)&&(e.key==='k'||e.key==='K')){
    e.preventDefault();
    if(PALETTE_OPEN)closePalette();else openPalette();
    return true;
  }
  if(!PALETTE_OPEN)return false;
  if(e.key==='Escape'){e.preventDefault();closePalette();return true;}
  if(e.key==='ArrowDown'){e.preventDefault();movePalette(1);return true;}
  if(e.key==='ArrowUp'){e.preventDefault();movePalette(-1);return true;}
  if(e.key==='Enter'){e.preventDefault();runPalette();return true;}
  if(e.target&&e.target.id==='palette-input')return false;
  return false;
}
document.getElementById('palette-input').addEventListener('input',()=>{PALETTE_INDEX=0;renderPalette();});
document.getElementById('palette').addEventListener('click',e=>{if(e.target===e.currentTarget)closePalette();});
document.getElementById('b-palette').onclick=openPalette;
document.getElementById('b-toggle-right').onclick=()=>document.getElementById('right-rail').classList.toggle('collapsed');
document.querySelectorAll('#pane-icons .pane-icon').forEach(b=>b.onclick=()=>setPane(b.dataset.pane));
document.getElementById('b-new-shoot-tab').onclick=()=>document.getElementById('b-import-toggle').click();
document.getElementById('cal-prev').onclick=()=>{CAL_MONTH--;if(CAL_MONTH<0){CAL_MONTH=11;CAL_YEAR--;}renderCalendar();};
document.getElementById('cal-next').onclick=()=>{CAL_MONTH++;if(CAL_MONTH>11){CAL_MONTH=0;CAL_YEAR++;}renderCalendar();};
document.getElementById('cal-today').onclick=()=>{const now=new Date();CAL_YEAR=now.getFullYear();CAL_MONTH=now.getMonth();CAL_SELECTED_MD=todayMd();renderCalendar();};
document.getElementById('catalog-search').addEventListener('input',e=>{
  const q=e.target.value.trim();
  if(q.length<2)return;
  findSessionsByName(q).forEach(s=>expandTreeToMonth(String(s.date||'').slice(0,7)));
  renderCatalogTree();
});
document.getElementById('catalog-search').addEventListener('keydown',async e=>{
  if(e.key==='Enter'){
    const v=e.target.value.trim();
    const matches=findSessionsByName(v);
    if(matches.length){
      const s=matches[matches.length-1];
      expandTreeToMonth(String(s.date||'').slice(0,7));
      openSessionTab(s.path);
      setProgress(matches.length>1?`found ${matches.length} sessions matching "${v}" — opened ${s.date}-${s.name}`:`found session ${s.date}-${s.name}`,1,1);
      return;
    }
    const tab=activeTab();
    if(!(tab&&tab.kind==='month'))await setMode('library');
    document.getElementById('lib-name').value=v;
    loadLibrary(true);
  }
});
document.getElementById('lib-hide-session').onchange=e=>{
  LIB_HIDE=!!e.target.checked;
  const tab=activeTab();
  if(tab&&(tab.kind==='month'||tab.kind==='loose'))openMonthTab(tab.month,LIB_HIDE);
  if(PALETTE_OPEN)renderPalette();
};
document.getElementById('lib-dupes').onchange=e=>{
  document.getElementById('lib-dupe-state').style.display=e.target.checked?'inline-block':'none';
  document.getElementById('lib-dupe-export').style.display=e.target.checked?'':'none';
  if(MODE==='library')loadLibrary(true);
};
document.getElementById('lib-dupe-state').onchange=()=>{if(MODE==='library')loadLibrary(true);};
document.getElementById('lib-dupe-export').onclick=()=>{location.href='/api/dupe-export?format=csv';};
document.getElementById('lib-delete-queue-review').onclick=openDq;
document.querySelectorAll('#sessionize-panel .sz-mode').forEach(b=>b.onclick=()=>{SZ.mode=b.dataset.mode;renderSz();});
document.getElementById('sz-create-new').onclick=szCreateNew;
document.getElementById('sz-new-name').addEventListener('keydown',e=>{if(e.key==='Enter'){e.stopPropagation();szCreateNew();}});
document.getElementById('b-split-before').onclick=()=>{
  if(SZ.anchor===null||SZ.selStart<=0||!SZ.frames.length)return;
  SZ.cuts.add(SZ.selStart);renderSz();
};
document.getElementById('b-split-after').onclick=()=>{
  if(SZ.anchor===null||SZ.selEnd+1>=SZ.frames.length||!SZ.frames.length)return;
  SZ.cuts.add(SZ.selEnd+1);renderSz();
};
document.getElementById('b-remove-marker').onclick=()=>{
  if(SZ.anchor===null||SZ.selStart<=0||!SZ.frames.length)return;
  SZ.cuts.delete(SZ.selStart);renderSz();
};
document.getElementById('sz-confirm').onclick=async()=>{
  if(!SZ.frames.length||!SZ.parent)return;
  const rs=szRanges().map(r=>({start:r.start,end:r.end,name:(SZ.names[r.start]||'').trim()}));
  const missing=rs.filter(r=>!r.name);
  if(missing.length){szStatus('every range needs a name');return;}
  document.getElementById('sz-confirm').disabled=true;
  szStatus('creating '+rs.length+' sessions…');
  try{
    const d=await api('/api/sessionize',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(szSessionizeBody(rs))});
    SZ.jobKey=d.job;
    szPoll();
  }catch(e){
    szStatus('failed: '+e.message);
    document.getElementById('sz-confirm').disabled=false;
  }
};
async function szPoll(){
  if(SZ.timer)clearTimeout(SZ.timer);
  try{
    const j=await api('/api/job?path='+encodeURIComponent(SZ.jobKey));
    if(j.state==='running'){
      const pct=(Number.isFinite(j.total)&&j.total)?` ${j.progress||0}/${j.total}`:'';
      szStatus((j.log||'working')+pct);
      SZ.timer=setTimeout(szPoll,500);return;
    }
    if(j.state==='error'){
      szStatus('failed: '+(j.error||'unknown'));
      document.getElementById('sz-confirm').disabled=false;
      document.getElementById('sz-create-new').disabled=false;return;
    }
    if(j.state==='done'){
      const made=(j.sessions||[]).map(s=>s.name+' ('+s.count+')').join(', ');
      szStatus('created: '+made);
      document.getElementById('sz-confirm').disabled=false;
      document.getElementById('sz-create-new').disabled=false;
      await loadSessions();
      // Open the new sessions so they show up as tabs and in the left tree.
      (j.sessions||[]).forEach(s=>{if(s.path)openSessionTab(s.path);});
      return;
    }
    SZ.timer=setTimeout(szPoll,500);
  }catch(e){
    szStatus('poll failed: '+e.message);
    document.getElementById('sz-confirm').disabled=false;
    document.getElementById('sz-create-new').disabled=false;
  }
}
// --- GSD-340: look-comparison grid (focused frame, mono variant) ---
const LG={mode:null,stem:null,tiles:[],sel:null,timer:null,job:null};
function lgStatus(text){const el=document.getElementById('lg-status');if(el)el.textContent=text||'';}
function lgOpen(mode){
  const tab=activeTab();
  if(!tab||tab.kind!=='session'){setProgress('The look grid grades a shoot — open a shoot tab first');return;}
  if(!ITEMS.length){setProgress('nothing to compare — this session has no frames yet');return;}
  const it=ITEMS[FOCUS]||ITEMS[0];
  LG.mode=mode;LG.stem=it.stem;LG.tiles=[];LG.sel=null;LG.job=null;
  if(LG.timer){clearTimeout(LG.timer);LG.timer=null;}
  document.getElementById('lg-title').textContent=`${mode==='steps'?'tune steps':'film stocks'} — ${it.stem}`;
  document.getElementById('lg-tiles').innerHTML='<div class="cnote">rendering tiles… (only the first run per frame pays the render)</div>';
  lgStatus('starting grid…');
  document.getElementById('lg-apply').disabled=true;
  document.getElementById('lg-default').disabled=true;
  document.getElementById('look-grid').classList.add('open');
  api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:SESS,op:'grade-grid',stem:it.stem,mode})})
    .then(d=>lgPollTiles(d.job))
    .catch(e=>{lgStatus('failed: '+e.message);});
}
function lgPollTiles(jobKey){
  LG.job=jobKey||LG.job;
  if(LG.timer)clearTimeout(LG.timer);
  LG.timer=setTimeout(async()=>{
    LG.timer=null;
    try{
      const j=await api('/api/job?path='+encodeURIComponent(LG.job));
      if(j.state==='running'){lgStatus('rendering: '+(j.log||'…'));lgPollTiles();return;}
      if(j.state==='error'){lgStatus('failed: '+(j.error||'unknown'));return;}
      if(j.state==='done'){LG.tiles=j.tiles||[];lgRenderTiles();return;}
      lgPollTiles();
    }catch(e){lgStatus('poll failed: '+e.message);}
  },600);
}
function lgRenderTiles(){
  const box=document.getElementById('lg-tiles');
  box.innerHTML=LG.tiles.map((t,i)=>`<button class="lg-tile${LG.sel===i?' sel':''}" data-i="${i}" title="${escAttr(t.label)}"><img loading="lazy" src="/api/grid-tile?token=${t.token}" alt="${escAttr(t.label)}"><span>${escHtml(t.label)}</span></button>`).join('')||'<div class="cnote">no tiles returned</div>';
  box.querySelectorAll('.lg-tile').forEach(b=>b.onclick=()=>{LG.sel=+b.dataset.i;lgRenderTiles();});
  document.getElementById('lg-apply').disabled=LG.sel===null;
  document.getElementById('lg-default').disabled=LG.sel===null;
  lgStatus(LG.sel===null?`${LG.tiles.length} tiles — click one to pick a look`:`picked: ${LG.tiles[LG.sel].label}`);
}
function lgWaitJob(jobKey,onDone,onFail){
  const tick=setInterval(async()=>{
    try{
      const j=await api('/api/job?path='+encodeURIComponent(jobKey));
      if(j.state==='running'){lgStatus(j.log||'working…');return;}
      clearInterval(tick);
      if(j.state==='done')onDone(j);else onFail(j.error||'failed');
    }catch(e){clearInterval(tick);onFail(e.message);}
  },900);
}
function lgApply(){
  if(LG.sel===null)return;
  const t=LG.tiles[LG.sel];
  const btn=document.getElementById('lg-apply');btn.disabled=true;
  document.getElementById('lg-default').disabled=true;
  lgStatus(`grading ${LG.stem} with ${t.label} (full quality, a few seconds)…`);
  api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:SESS,op:'grade-tile',stem:LG.stem,stock:t.stock,tune:t.tune})})
    .then(d=>lgWaitJob(d.job,
      j=>{lgStatus('applied to frame: '+(j.log||t.label));IMAGE_VERSION++;load();btn.disabled=false;document.getElementById('lg-default').disabled=false;},
      err=>{lgStatus('apply failed: '+err);btn.disabled=false;document.getElementById('lg-default').disabled=false;}
    ))
    .catch(e=>{lgStatus('failed: '+e.message);btn.disabled=false;});
}
async function lgDefault(){
  if(LG.sel===null)return;
  const t=LG.tiles[LG.sel];
  document.getElementById('lg-apply').disabled=true;
  document.getElementById('lg-default').disabled=true;
  lgStatus(`saving ${t.label} as session default…`);
  try{
    const d=await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:SESS,op:'grade-default',stock:t.stock,tune:t.tune})});
    lgWaitJob(d.job,async j=>{
      lgStatus('session default: '+(j.log||t.label));
      if(t.tune){await loadTune();if(MODE==='grading')scheduleTunePreview(300);}else{document.getElementById('stock').value=t.stock;}
      document.getElementById('lg-apply').disabled=false;
      document.getElementById('lg-default').disabled=false;
    },err=>{lgStatus('failed: '+err);document.getElementById('lg-apply').disabled=false;document.getElementById('lg-default').disabled=false;});
  }catch(e){lgStatus('failed: '+e.message);}
}
function lgClose(){
  const box=document.getElementById('look-grid');
  if(box)box.classList.remove('open');
  if(LG.timer){clearTimeout(LG.timer);LG.timer=null;}
}
document.getElementById('b-grid-stocks').onclick=()=>lgOpen('stocks');
document.getElementById('b-grid-steps').onclick=()=>lgOpen('steps');
document.getElementById('lg-close').onclick=lgClose;
document.getElementById('lg-apply').onclick=lgApply;
document.getElementById('lg-default').onclick=lgDefault;
document.addEventListener('keydown',e=>{if(e.key==='Escape')lgClose();});
const PAGE_QP=new URLSearchParams(location.search);
const WANT_SESSION=PAGE_QP.get('session');
const WANT_MODE=PAGE_QP.get('mode')||'';
const WANT_MD=PAGE_QP.get('month_day')||PAGE_QP.get('day')||'';
const WANT_GRID=PAGE_QP.get('grid')||'';
if(WANT_SESSION)SESS=WANT_SESSION;
if(WANT_MD)document.getElementById('otd-day').value=WANT_MD;
if(WANT_MD)CAL_SELECTED_MD=WANT_MD;
restoreSidebarState();
if(PAGE_QP.get('dupes')){
  document.getElementById('lib-dupes').checked=true;
  document.getElementById('lib-dupe-state').style.display='inline-block';
  document.getElementById('lib-dupe-export').style.display='';
}
renderPaneChrome();
renderTabs();
loadCatalogMonths();
loadDayCounts();
renderSz();
loadSessions();
const WANT_SZ_PATH=PAGE_QP.get('path')||'';
if(WANT_SZ_PATH){setPane('sessionize');szLoad(WANT_SZ_PATH);}
if(WANT_GRID==='stocks'||WANT_GRID==='steps'){
  const gTimer=setInterval(()=>{
    if(ITEMS.length){clearInterval(gTimer);setPane('grade');lgOpen(WANT_GRID);}
  },300);
}
</script></body></html>
"""

STRIP_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>photo date strip</title>
<style>
@font-face{font-family:Oswald;src:url(/font/Oswald-Medium.ttf) format("truetype");font-weight:500;font-style:normal;font-display:swap}
@font-face{font-family:"JetBrainsMono NF";src:url(/font/JetBrainsMonoNerdFont-Regular.ttf) format("truetype");font-weight:400;font-style:normal;font-display:swap}
body{font-family:system-ui,sans-serif;background:#2e3440;color:#d8dee9;margin:0}
header{padding:10px 16px;background:#2e3440;display:flex;gap:16px;align-items:center;border-bottom:1px solid #4c566a;flex-wrap:wrap}
a{color:#88c0d0}
select,button,input{background:#3b4252;color:#d8dee9;border:1px solid #4c566a;border-radius:6px;padding:6px 10px;font-size:14px}
button{cursor:pointer}button:hover{background:#4c6885}
button.primary{color:#d8dee9;border-color:#81a1c1;background:#4c6885;font-weight:700}
#months{display:flex;gap:6px;flex-wrap:wrap;padding:10px 16px;background:#252b34;border-bottom:1px solid #434c5e}
.month-btn.active{background:#4c6885;border-color:#81a1c1;color:#eceff4}
.month-btn{font-family:"JetBrainsMono NF",ui-monospace,monospace;font-size:12px}
#otd{padding:10px 16px;background:#3b4252;border-bottom:1px solid #434c5e;font-size:13px}
#strip{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;padding:12px 16px}
.day-panel{background:#252b34;border:1px solid #434c5e;border-radius:8px;min-height:220px}
.day-panel.selected{border-color:#6e8f5e;box-shadow:0 0 0 1px #56704d inset}
.day-head{display:flex;justify-content:space-between;padding:8px 10px;border-bottom:1px solid #434c5e;font:600 12px Oswald,"Arial Narrow",system-ui,sans-serif;text-transform:uppercase;letter-spacing:.12em}
.day-role{color:#88c0d0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;padding:10px}
.card{background:#21262f;border:1px solid #434c5e;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;cursor:pointer}
.card.corrected{background:#2e3a33;border-color:#6e8f5e}
.card.hit{outline:1px solid #81a1c1;box-shadow:0 0 0 2px #3b4a5e}
.card img.thumb{width:100%;height:150px;object-fit:cover;display:block;background:#3b4252}
.badges{display:flex;justify-content:space-between;gap:6px;padding:6px 8px 0;font:600 10px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}
.state{padding:1px 5px;border-radius:4px;background:#3b4252;color:#c3cad6}
.state.corrected{background:#3f4c38;color:#b5cc9f}
.date-label{color:#7b8698;font-family:"JetBrainsMono NF",ui-monospace,monospace;font-weight:400;letter-spacing:0;text-transform:none}
.fname{padding:6px 8px 0;font:12px "JetBrainsMono NF",ui-monospace,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fsub{padding:2px 8px 8px;color:#7b8698;font-size:11px}
.empty{padding:10px;color:#7b8698;font-size:12px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.86);display:none;align-items:center;justify-content:center;z-index:50;padding:20px}
.modal.open{display:flex}
.modal-box{background:#3b4252;border:1px solid #4c566a;border-radius:8px;max-width:min(1100px,96vw);max-height:94vh;overflow:auto}
.modal-box img{display:block;max-width:100%;max-height:70vh;margin:0 auto;background:#000}
.modal-meta{padding:10px 12px;font:12px "JetBrainsMono NF",ui-monospace,monospace;color:#c3cad6;line-height:1.5}
@media(max-width:800px){#strip{grid-template-columns:1fr}}
</style></head><body>
<header>
<strong>date strip</strong>
<a href="/">cull UI</a>
<a href="/today">on this day</a>
<label>source <select id="source"><option value="">(all sources)</option></select></label>
<label>day <input id="day" size="12" placeholder="YYYY-MM-DD"></label>
<button id="b-day">show day</button>
<span id="status" style="color:#7b8698;font-size:12px"></span>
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
function largeFor(f){return f.thumb_large||(thumbFor(f)+(thumbFor(f).includes('?')?'&':'?')+'edge=2560');}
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


def _owner_queue_manifest() -> Path | None:
    """The most recently written owner-queue manifest, if any."""
    from .reclaim import default_manifest_dir

    try:
        files = sorted(
            default_manifest_dir().glob("*-owner-queue.json"),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    return files[0] if files else None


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
    catalog: dict | None = None,
    explicit: dict | None = None,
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

        if explicit:
            sessions = [sessionize.create_session_from_frames(
                cfg,
                str(explicit.get("source") or ""),
                [str(p) for p in (explicit.get("paths") or [])],
                str(explicit.get("name") or ""),
                mode=mode, progress=_prog,
            )]
        elif catalog:
            sessions = sessionize.create_sessions_from_catalog(
                cfg,
                str(catalog.get("source") or ""),
                str(catalog.get("prefix") or ""),
                ranges if isinstance(ranges, list) else [],
                mode=mode, progress=_prog,
            )
        else:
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


def _do_job(cfg: UserConfig, path: str, op: str, extra: dict, job_key: str | None = None) -> None:
    """Background worker: run one pipeline op, record outcome in _jobs.

    ``job_key`` lets the look-grid ops keep their own job slot, so a long
    tune-preview or grade run on the same session never blocks or masks them.
    """
    from .export import run_export
    from .grade import run_grade, run_preview
    from .meta import run_meta
    from .proof import run_proof

    key = job_key or path
    t0 = time.time()
    grid_result: dict = {}
    try:
        s = load_session(path)
        report = lambda done, total, label: _report_job_progress(
            key, done, total, f"{label} {done}/{total}"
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
        elif op == "grade-grid":
            from . import grade as grade_mod

            tiles = grade_mod.render_grid_tiles(
                cfg, s, str(extra.get("stem") or ""), str(extra.get("mode") or "stocks"),
                progress=report,
            )
            grid_result = {"tiles": tiles}
            log = f"grid ready: {len(tiles)} tiles"
        elif op == "grade-tile":
            from . import grade as grade_mod

            outs = grade_mod.apply_look_tile(
                cfg, s, str(extra.get("stem") or ""), str(extra.get("stock") or ""),
                extra.get("tune"),
            )
            log = f"tile graded: {','.join(outs)}"
        elif op == "grade-default":
            from . import grade as grade_mod

            changed = grade_mod.set_look_default(s, extra.get("stock"), extra.get("tune"))
            log = "default set: " + json.dumps(changed, sort_keys=True)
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
            _jobs[key] = {"state": "done", "op": op, "log": f"{log} ({dt:.0f}s)",
                           "progress": 1, "total": 1, "error": "",
                           "updated": time.time(), **grid_result}
    except Exception as e:  # noqa: BLE001 — surfaced to UI poll
        with _jobs_lock:
            _jobs[key] = {"state": "error", "op": op, "log": "",
                           "error": str(e), "updated": time.time()}


def _parse_http_range(header: str | None, size: int) -> tuple[int, int, bool]:
    """Parse a single-range ``Range`` header against a file size.

    Returns ``(start, end_inclusive, is_partial)``.  A missing or malformed
    header serves the whole file; a well-formed but unsatisfiable range
    raises ``ValueError`` so the caller can answer 416.
    """
    if size <= 0:
        raise ValueError("empty file has no ranges")
    if not header or not header.strip().lower().startswith("bytes="):
        return 0, size - 1, False
    spec = header.strip()[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return 0, size - 1, False
    first, _, last = spec.partition("-")
    try:
        if first.strip() == "":
            suffix = int(last.strip())
            if suffix <= 0:
                return 0, size - 1, False
            return max(0, size - suffix), size - 1, True
        start = int(first.strip())
        end = size - 1 if last.strip() == "" else int(last.strip())
    except ValueError:
        return 0, size - 1, False
    if start < 0 or start >= size or end < start:
        raise ValueError("range not satisfiable")
    return start, min(end, size - 1), True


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
            elif u.path == FONT_MONO_ROUTE:
                # GSD-329: JetBrainsMono NF for timecode/palette mono text.
                if not FONT_MONO_FILE.is_file():
                    self.send_error(404, "font file not found")
                    return
                self._send(
                    FONT_MONO_FILE.read_bytes(),
                    "font/ttf",
                    {"Cache-Control": "public, max-age=86400"},
                )
            elif u.path == "/api/day-counts":
                src = q.get("source", [""])[0] or None
                try:
                    payload = catalog_day_counts(cfg.catalog_path, source=src)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/sessionize":
                try:
                    from . import sessionize

                    # Catalog mode (?source=&prefix=) lists stills from the
                    # catalog: the scanned NAS root need not exist locally.
                    cat_source = q.get("source", [""])[0]
                    cat_prefix = q.get("prefix", [""])[0]
                    if cat_source:
                        parent = None
                        frames = sessionize.list_catalog_frames(
                            cfg, cat_source, cat_prefix
                        )
                        payload_path = f"catalog:{cat_source}:{cat_prefix}"
                    else:
                        parent = _allowed_source(Path(q.get("path", [""])[0]))
                        frames = sessionize.list_frames(cfg, parent)
                        payload_path = str(parent)
                    gap_minutes = sessionize.resolve_gap_minutes(
                        cfg, q.get("gap_minutes", [None])[0]
                    )
                    payload = {
                        "path": payload_path,
                        "source": cat_source,
                        "prefix": cat_prefix if cat_source else "",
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
                from . import thumbs as _thumbs

                edge = _thumbs.THUMB_EDGE
                raw_edge = q.get("edge", [""])[0]
                large = q.get("large", ["0"])[0].lower() in ("1", "true", "yes")
                if raw_edge:
                    try:
                        edge = int(raw_edge)
                    except ValueError:
                        self.send_error(400, "edge must be an integer")
                        return
                elif large:
                    edge = _thumbs.LARGE_EDGE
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
            elif u.path == "/api/video":
                # Catalog video playback: streams the original (local file,
                # or a bounded SSH range read from the NAS) with HTTP Range
                # support so the browser player can seek.  The row lookup
                # means no arbitrary filesystem path is ever served.
                source = q.get("source", [""])[0]
                rel = q.get("path", [""])[0]
                if not source or not rel:
                    self.send_error(400, "source and path are required")
                    return
                try:
                    from . import thumbs

                    media = thumbs.video_playback(cfg, source, rel)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                local_path = media["local_path"]
                remote_path = media["remote_path"]
                if local_path is None and (
                    not remote_path or not cfg.nas_host
                ):
                    self.send_error(404, "no playable source for that video")
                    return
                size = int(media["size"])
                if size <= 0:
                    self.send_error(404, "video file is empty or missing")
                    return
                try:
                    start, end, partial = _parse_http_range(
                        self.headers.get("Range"), size
                    )
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = end - start + 1
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", media["content_type"])
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                if partial:
                    self.send_header(
                        "Content-Range", f"bytes {start}-{end}/{size}"
                    )
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                proc = None
                try:
                    if local_path is not None:
                        with local_path.open("rb") as fh:
                            fh.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = fh.read(min(256 * 1024, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    else:
                        proc = subprocess.Popen(
                            thumbs.remote_range_argv(
                                cfg.nas_host, remote_path, start, length
                            ),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,
                        )
                        remaining = length
                        while remaining > 0:
                            chunk = proc.stdout.read(min(256 * 1024, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass  # client sought away or disconnected mid-stream
                finally:
                    if proc is not None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
            elif u.path == "/api/grid-tile":
                # GSD-340: a cached look-grid tile by token only — tokens are
                # the cache key hex, no filesystem path ever comes from the
                # client.
                token = q.get("token", [""])[0]
                import re as _re

                if not _re.fullmatch(r"[0-9a-f]{64}", token):
                    self.send_error(400, "token must be a 64-char hex key")
                    return
                from .grade import grid_cache_dir

                tile = grid_cache_dir() / f"{token}.jpg"
                if not tile.is_file():
                    self.send_error(404, "no such tile (render the grid again)")
                    return
                self._send(
                    tile.read_bytes(),
                    "image/jpeg",
                    {"Cache-Control": "public, max-age=31536000, immutable"},
                )
            elif u.path == "/api/dupes-of":
                # GSD-346: every identical copy of one catalog file.
                source = q.get("source", [""])[0]
                rel = q.get("path", [""])[0]
                if not source or not rel:
                    self.send_error(400, "source and path are required")
                    return
                try:
                    from . import dupes as dupes_mod

                    payload = dupes_mod.dupe_twins(
                        cfg.catalog_path, source=source, relative_path=rel
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps(payload).encode())
            elif u.path == "/api/dupe-export":
                source = q.get("source", [""])[0] or None
                try:
                    from . import dupes as dupes_mod

                    manifest = dupes_mod.delete_manifest(cfg.catalog_path, source=source)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                if q.get("format", [""])[0] == "csv":
                    body = dupes_mod.manifest_csv(manifest).encode()
                    self._send(
                        body, "text/csv; charset=utf-8",
                        {"Content-Disposition": 'attachment; filename="dupe-delete-manifest.csv"'},
                    )
                    return
                self._send(json.dumps(manifest).encode())
            elif u.path == "/api/reclaim/state":
                try:
                    from . import reclaim as reclaim_mod

                    path = _owner_queue_manifest()
                    status = reclaim_mod.manifest_status(path) if path else {"exists": False}
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"status": status}).encode())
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
                        sort=q.get("sort", ["date"])[0] or "date",
                        soft_threshold=cfg.sharpness_soft_threshold,
                        no_session=q.get("no_session", [""])[0]
                        in ("1", "true", "yes"),
                        dupes_only=q.get("dupes", [""])[0] in ("1", "true", "yes"),
                        dupe_state=q.get("dupe_state", ["all"])[0] or "all",
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                twin_map: dict[str, int] = {}
                try:
                    from . import dupes as dupes_mod

                    page_shas = [
                        f["sha256"]
                        for f in payload.get("frames", [])
                        if f.get("sha256")
                    ]
                    twin_map = dupes_mod.twin_counts(cfg.catalog_path, shas=page_shas)
                except CatalogSchemaError:
                    twin_map = {}
                for frame in payload.get("frames", []):
                    frame["thumb"] = thumbs.thumb_url(
                        frame["source"], frame["relative_path"]
                    )
                    frame["thumb_large"] = thumbs.thumb_url(
                        frame["source"],
                        frame["relative_path"],
                        edge=thumbs.LARGE_EDGE,
                    )
                    if frame.get("frame_class") == "video":
                        frame["video"] = thumbs.video_url(
                            frame["source"], frame["relative_path"]
                        )
                    sha = frame.get("sha256")
                    if sha:
                        count = twin_map.get(sha, 1)
                        frame["dupes"] = count
                        if count > 1:
                            frame["reclaim_bytes"] = int(
                                frame.get("size_bytes") or 0
                            ) * (count - 1)
                try:
                    payload["roots"] = catalog_source_roots(cfg.catalog_path)
                except CatalogSchemaError:
                    payload["roots"] = {}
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
                mode = str(data.get("mode") or "copied")
                ranges = data.get("ranges")
                cat_source = str(data.get("source") or "")
                catalog = None
                explicit = None
                parent = None
                if cat_source and isinstance(data.get("paths"), list):
                    # Explicit selection: create from exactly these frames.
                    explicit = {
                        "source": cat_source,
                        "paths": [str(p) for p in data["paths"]],
                        "name": str(data.get("name") or ""),
                    }
                    job_key = f"sessionize:explicit:{cat_source}:{explicit['name']}"
                elif cat_source:
                    catalog = {
                        "source": cat_source,
                        "prefix": str(data.get("prefix") or ""),
                    }
                    job_key = (
                        f"sessionize:catalog:{cat_source}:{catalog['prefix']}"
                    )
                else:
                    try:
                        parent = _allowed_source(Path(str(data.get("path", ""))))
                    except (OSError, ValueError) as e:
                        self.send_error(400, str(e))
                        return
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
                    args=(cfg, job_key, str(parent or ""), mode, ranges, catalog, explicit),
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
            if u.path == "/api/dupe-mark":
                # GSD-346: per-copy keep/delete verdict for duplicate sets.
                try:
                    from . import dupes as dupes_mod

                    result = dupes_mod.mark_dupe(
                        cfg.catalog_path,
                        source=str(data.get("source") or ""),
                        relative_path=str(
                            data.get("path") or data.get("relative_path") or ""
                        ),
                        action=str(data.get("action") or ""),
                    )
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except ValueError as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, **result}).encode())
                return
            if u.path == "/api/reclaim/manifest":
                # Build (or rebuild) the delete list from the owner's marks.
                try:
                    from . import reclaim as reclaim_mod

                    manifest = reclaim_mod.build_manifest_from_marks(
                        cfg.catalog_path,
                        source=str(data.get("source") or "") or None,
                    )
                    path = reclaim_mod.write_manifest(manifest)
                    status = reclaim_mod.manifest_status(path)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except Exception as e:  # ReclaimError etc.
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, "status": status}).encode())
                return
            if u.path == "/api/reclaim/approve":
                try:
                    from . import reclaim as reclaim_mod

                    path = _owner_queue_manifest()
                    if path is None:
                        self.send_error(400, "build the delete list first")
                        return
                    approved = reclaim_mod.approve_manifest(
                        path,
                        approver=str(data.get("approver") or "JD").strip()[:64] or "JD",
                        note=str(data.get("note") or "")[:200] or None,
                    )
                    status = reclaim_mod.manifest_status(path)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except Exception as e:
                    self.send_error(400, str(e))
                    return
                self._send(json.dumps({"ok": True, "status": status}).encode())
                return
            if u.path == "/api/reclaim/delete":
                # Execute the signed delete list. The confirm word must come
                # from the client twice-armed button; totals are re-checked.
                try:
                    from . import reclaim as reclaim_mod

                    path = _owner_queue_manifest()
                    if path is None:
                        self.send_error(400, "build the delete list first")
                        return
                    manifest = reclaim_mod.load_manifest(path)
                    totals = manifest.get("totals") or {}
                    srcs = {str(e.get("source") or "") for e in manifest.get("entries") or []}
                    remote_root = None
                    if len(srcs) == 1:
                        remote_root = catalog_source_roots(cfg.catalog_path).get(next(iter(srcs)))
                    result = reclaim_mod.delete_manifest(
                        manifest,
                        confirm=str(data.get("confirm") or ""),
                        db_path=cfg.catalog_path,
                        remote_root=remote_root,
                        expected_files=int(totals.get("copies") or 0),
                        expected_bytes=int(totals.get("bytes") or 0),
                        manifest_file=path,
                    )
                    record = None
                    record_error = None
                    if result.get("deleted"):
                        try:
                            record = reclaim_mod.record_delete(
                                manifest, result, db_path=cfg.catalog_path
                            )
                        except Exception as e:
                            # Deletion already happened; report a recording
                            # failure without hiding the physical delete result.
                            record_error = str(e)[:300]
                    status = reclaim_mod.manifest_status(path)
                except CatalogSchemaError as e:
                    self.send_error(500, str(e))
                    return
                except Exception as e:
                    self.send_error(400, str(e)[:400])
                    return
                self._send(
                    json.dumps(
                        {
                            "ok": True,
                            "result": result,
                            "record": record,
                            "record_error": record_error,
                            "status": status,
                        }
                    ).encode()
                )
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
                if op not in ("proof", "grade", "meta", "clear-tags", "export", "preview",
                              "grade-grid", "grade-tile", "grade-default"):
                    self.send_error(400, f"bad op {op!r}")
                    return
                path = str(s.root())
                # The look-grid ops get their own job slot so a running
                # preview/grade never blocks or masks grid progress/errors.
                slot = f"{op}:{path}" if op.startswith("grade-") and op != "grade" else path
                with _jobs_lock:
                    cur = _jobs.get(slot, {}).get("state", "idle")
                    if cur == "running":
                        self.send_error(409, f"{cur} already running")
                        return
                    _jobs[slot] = {"state": "running", "op": op, "log": "",
                                   "progress": None, "total": None,
                                   "error": "", "updated": time.time()}
                extra = {"stock": data.get("stock"), "keywords": data.get("keywords", ""),
                         "gps": data.get("gps"), "gps_stems": data.get("gps_stems"),
                         "time_shift": data.get("time_shift"),
                         "stems": data.get("stems") or data.get("stem"),
                         "stem": data.get("stem"), "mode": data.get("mode"),
                         "tune": data.get("tune")}
                t = threading.Thread(target=_do_job, args=(cfg, path, op, extra, slot),
                                     daemon=True)
                t.start()
                self._send(json.dumps({"ok": True, "op": op, "job": slot}).encode())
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
