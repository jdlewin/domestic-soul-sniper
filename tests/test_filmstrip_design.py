"""GSD-328: the filmstrip rows in web.py follow the Elyx library/cull-proofs designs.

Covers the parts that can be checked without a browser:

- the filmstrip CSS colour tokens in ``web.py`` match
  ``design/elyx/tokens/colors.elyx`` (values, not just names);
- the @font-face block points at the served font route and keeps the OFL note,
  with a fallback family behind Oswald;
- ``/font/Oswald-Medium.ttf`` serves the repo font as ``font/ttf`` and a missing
  file is a 404 (the CSS fallback then applies);
- strip grouping, per-page roll labels, edge-print text, unknown-date cells and
  badge text behave as the design shows — run the page's own JS helpers under
  node (skipped when node is not on the box).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import web
from domestic_soul_sniper.web import PAGE

ROOT = Path(__file__).resolve().parents[1]
COLORS_ELY = ROOT / "design" / "elyx" / "tokens" / "colors.elyx"
FONT = ROOT / "design" / "elyx" / "fonts" / "Oswald-Medium.ttf"


def _normalize_color(value: str) -> str:
    v = value.strip().lower()
    named = {".black": (0, 0, 0), "black": (0, 0, 0), ".white": (255, 255, 255), "white": (255, 255, 255)}
    if v in named:
        r, g, b = named[v]
        return f"rgba({r},{g},{b},1)"
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
        return f"rgba({r},{g},{b},1)"
    m = re.fullmatch(r"rgba?\(([^)]+)\)", v)
    assert m, value
    parts = [p.strip() for p in m.group(1).split(",")]

    def channel(p: str) -> int:
        return round(float(p.rstrip("%")) * 255 / 100) if p.endswith("%") else int(p)

    r, g, b = (channel(p) for p in parts[:3])
    a = round(float(parts[3]), 2) if len(parts) == 4 else 1.0
    return f"rgba({r},{g},{b},{a:g})"


def _design_colors() -> dict[str, str]:
    body = re.search(r"export colors = tokens \{(.*?)^\}", COLORS_ELY.read_text(), re.DOTALL | re.MULTILINE).group(1)
    body = re.sub(r"//[^\n]*", "", body)
    raw = dict(re.findall(r"^\s*([\w-]+)\s*:\s*(.*?)\s*,?\s*$", body, re.MULTILINE))
    # Newer designs add semantic aliases such as ``background-primary: page-bg``;
    # resolve them to the colour token they point at.
    resolved: dict[str, str] = {}
    for name in raw:
        value = raw[name]
        seen: set[str] = set()
        while value in raw and value not in seen:
            seen.add(value)
            value = raw[value]
        resolved[name] = value
    return resolved


def _page_tokens() -> dict[str, str]:
    block = re.search(r":root\{(.*?)\}", PAGE, re.DOTALL)
    assert block, "PAGE has no :root token block"
    return dict(re.findall(r"(--ds-[A-Za-z-]+)\s*:\s*([^;]+);", block.group(1)))


def test_filmstrip_color_tokens_match_the_elyx_colors():
    design = {k: _normalize_color(v) for k, v in _design_colors().items()}
    page = {k[len("--ds-colors-") :]: _normalize_color(v) for k, v in _page_tokens().items() if k.startswith("--ds-colors-")}
    assert page, "PAGE has no --ds-colors-* tokens"
    for name, value in page.items():
        assert name in design, f"--ds-colors-{name} is not a token in colors.elyx"
        assert design[name] == value, f"--ds-colors-{name} drifted: page {value} vs design {design[name]}"
    # Every filmstrip colour reads its value from a --ds-colors-* token; the var()
    # fallback is the only raw colour allowed.
    css = PAGE.split("/* GSD-328 filmstrip rows")[1].split("</style>")[0]
    bare = re.sub(r"var\(--ds-[A-Za-z0-9-]+(?:,[^)]*)?\)", "", css)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", bare), "filmstrip CSS has a raw hex colour, use a --ds-colors-* token"


def test_font_face_points_at_the_font_route_with_a_fallback():
    assert '@font-face{font-family:Oswald;src:url(/font/Oswald-Medium.ttf) format("truetype")' in PAGE
    assert "SIL Open Font License 1.1" in PAGE
    assert 'font-family:Oswald,"Arial Narrow",system-ui,sans-serif' in PAGE
    print_rule = next(line for line in PAGE.splitlines() if line.startswith(".film-print{"))
    assert "overflow:hidden" in print_rule and "letter-spacing:.46em" in print_rule
    assert FONT.is_file() and FONT.stat().st_size > 0


def _serve(cfg, monkeypatch, font_path: Path | None = None):
    if font_path is not None:
        monkeypatch.setattr(web, "FONT_FILE", font_path)
    srv = web.make_server(cfg, 0)
    import threading

    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_font_route_serves_the_font_and_404s_when_missing(tmp_path: Path, monkeypatch):
    from domestic_soul_sniper.catalog import init_catalog
    from domestic_soul_sniper.config import UserConfig

    db = tmp_path / "catalog.db"
    init_catalog(db)
    cfg = UserConfig(catalog_path=str(db), archive_root=str(tmp_path / "archive"), tools={})
    srv, base = _serve(cfg, monkeypatch)
    try:
        with urllib.request.urlopen(f"{base}/font/Oswald-Medium.ttf") as resp:
            body = resp.read()
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "font/ttf"
        assert body == FONT.read_bytes()
        assert body[:4] == b"\x00\x01\x00\x00", "not a TrueType font"

        monkeypatch.setattr(web, "FONT_FILE", Path("/nonexistent/Oswald-Medium.ttf"))
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/font/Oswald-Medium.ttf")
        assert excinfo.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def _js_function(script: str, name: str) -> str:
    start = script.index("function " + name + "(")
    line_end = script.index("\n", start)
    first = script[start:line_end]
    if first.count("{") == first.count("}"):
        return first
    end = script.index("\n}\n", start)
    return script[start : end + 2]


def _page_script() -> str:
    return re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)


FILM_JS_NAMES = [
    "escapeHtml",
    "thumbUrlFor",
    "largeUrlFor",
    "fmtSize",
    "dupeBadge",
    "filmRollLabel",
    "filmDate",
    "filmRange",
    "filmEdgePrint",
    "filmProofsPrint",
    "filmClock",
    "filmCellHtml",
    "libBadge",
    "filmCard",
    "libFilmStrips",
]


def test_filmstrip_js_helpers_match_the_design(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = _page_script()
    parts = [_js_function(script, name) for name in FILM_JS_NAMES]
    consts_match = re.search(r"const FILM_STRIP=.*;", script)
    assert consts_match, "page script has no FILM_STRIP constant"
    consts = consts_match.group(0)
    harness = consts + "\n" + "\n".join(parts) + """
const frames=[1,2,3,4,5,6].map(i=>({source:'Family',relative_path:'2021/09/IMG_'+i+'.JPG',
  filename:'IMG_'+i+'.JPG',dt:i<3||i===6?null:'2021-09-'+String(20+i)+' 13:0'+i+':50',
  offset:'-05:00',cull_state:i===2?'keep':i===3?'reject':null,size_bytes:1000,
  folder:'2021/09',date_trusted:i!==4,session_ref:i===5?'sess-x':null}));
const html=libFilmStrips(frames);
const strips=html.split('<div class="filmstrip">').length-1;
const out={
  roll1:filmRollLabel(1),roll12:filmRollLabel(12),
  clockKnown:filmClock('2021-09-19 13:01:50','-05:00'),
  clockNoOffset:filmClock('2021-09-19 13:01:50',''),
  clockUnknown:filmClock('','-05:00'),
  clockNone:filmClock(null,null),
  edgeLibrary:filmEdgePrint('2016-10-24 13:01:50','2021-09-19 12:26:34'),
  edgeLibraryUnknown:filmEdgePrint(null,'2021-09-19 12:26:34'),
  edgeProofs:filmProofsPrint('2026-12-09 17:20:00','2026-12-09 17:44:00','acros'),
  edgeProofsColour:filmProofsPrint('2026-12-09 17:20:00','2026-12-10 17:44:00','portra'),
  badgeKeep:libBadge(frames[1]).text,badgeReject:libBadge(frames[2]).text,
  badgeSession:libBadge(frames[4]).text,badgeNeeds:libBadge(frames[3]).text,
  badgeBacklog:libBadge(frames[0]).text,
  strips,
  rolls:[...html.matchAll(/film-roll">(R\\d+)</g)].map(m=>m[1]),
  nos:[...html.matchAll(/edge-no">(\\d+)</g)].map(m=>m[1]),
  times:[...html.matchAll(/edge-time">([^<]*)</g)].map(m=>m[1]),
  prints:[...html.matchAll(/film-print">([^<]*)</g)].map(m=>m[1]),
  badges:[...html.matchAll(/fbadge ?([a-z]*)">([^<]*)</g)].map(m=>[m[1],m[2]]),
  cards:(html.match(/class="fcard/g)||[]).length,
};
console.log(JSON.stringify(out));
"""
    path = tmp_path / "film_harness.js"
    path.write_text(harness)
    done = subprocess.run([node, str(path)], capture_output=True, text=True, check=True)
    out = json.loads(done.stdout)

    assert out["roll1"] == "R01" and out["roll12"] == "R12"
    assert out["clockKnown"] == "13:01:50-05:00"
    assert out["clockNoOffset"] == "13:01:50"
    assert out["clockUnknown"] == "—:—:—" and out["clockNone"] == "—:—:—"
    assert out["edgeLibrary"] == (
        "2016-10-24 ⟶ 2021-09-19 · TRI-X PAN · SAFETY FILM · TRI-X PAN · SAFETY FILM"
    )
    assert out["edgeLibraryUnknown"] == "— ⟶ 2021-09-19 · TRI-X PAN · SAFETY FILM · TRI-X PAN · SAFETY FILM"
    assert out["edgeProofs"] == "2026-12-09 · ACROS · SAFETY FILM · 2026-12-09 · ACROS · SAFETY FILM"
    assert out["edgeProofsColour"] == (
        "2026-12-09 ⟶ 2026-12-10 · PORTRA · SAFETY FILM · 2026-12-09 ⟶ 2026-12-10 · PORTRA · SAFETY FILM"
    )
    assert out["badgeKeep"] == "keep" and out["badgeReject"] == "reject"
    assert out["badgeSession"] == "in_session" and out["badgeNeeds"] == "needs_date_fix"
    assert out["badgeBacklog"] == "backlog"

    # six frames -> two strips of four and two; rolls restart per page, numbers run on.
    assert out["strips"] == 2
    assert out["rolls"] == ["R01", "R02"]
    assert out["nos"] == ["001", "002", "003", "004", "005", "006"]
    assert out["cards"] == 6
    # strip 1: frames 1-4, dated frames 3-4 -> date range ends at frame 4 (09-24).
    assert out["prints"][0] == "— ⟶ 2021-09-24 · TRI-X PAN · SAFETY FILM · TRI-X PAN · SAFETY FILM"
    # strip 2: frames 5-6, frame 5 is dated and frame 6 is not -> range ends open.
    assert out["prints"][1] == "2021-09-25 ⟶ — · TRI-X PAN · SAFETY FILM · TRI-X PAN · SAFETY FILM"
    assert out["times"] == ["—:—:—", "—:—:—", "13:03:50", "13:04:50", "13:05:50", "—:—:—"]
    assert out["badges"] == [
        ["", "backlog"],
        ["keep", "keep"],
        ["reject", "reject"],
        ["needs", "needs_date_fix"],
        ["session", "in_session"],
        ["", "backlog"],
    ]
