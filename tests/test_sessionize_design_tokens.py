"""GSD-309: the Sessionizer strip CSS and its Elyx design share one token set.

The strip block in web.py now uses the Elyx CSS export (design/elyx/export/),
mapped to page selectors per design/elyx/README.md, with the design tokens
from design/elyx/sessionize-strip.elyx. These tests keep the two files from
drifting apart, on names AND values, and keep the .elyx file free of code
components.
"""

import re
from pathlib import Path

from domestic_soul_sniper.web import SESSIONIZE_PAGE

ROOT = Path(__file__).resolve().parents[1]
ELY = ROOT / "design" / "elyx" / "sessionize-strip.elyx"
VAR_PREFIXES = {"colors": "colors", "lengths": "lengths"}


def _elyx_text() -> str:
    return ELY.read_text(encoding="utf-8")


def _elyx_tokens() -> dict[str, dict[str, str]]:
    """Token groups with their values: {group: {name: raw value}}."""
    groups: dict[str, dict[str, str]] = {}
    for name, body in re.findall(
        r"^(\w+)\s*=\s*tokens\s*\{(.*?)^\}", _elyx_text(), re.DOTALL | re.MULTILINE
    ):
        body = re.sub(r"//[^\n]*", "", body)
        groups[name] = dict(
            re.findall(r"^\s*([\w-]+)\s*:\s*(.*?)\s*,?\s*$", body, re.MULTILINE)
        )
    return groups


def _css_tokens() -> dict[str, str]:
    block = re.search(r":root\{(.*?)\}", SESSIONIZE_PAGE, re.DOTALL)
    assert block, "SESSIONIZE_PAGE has no :root token block"
    return dict(re.findall(r"(--ds-[\w-]+)\s*:\s*([^;]+);", block.group(1)))


def _norm_color(value: str) -> str:
    """Compare colors by value, not spelling: hex, #rrggbbaa, rgb(a),
    rgb percentages (the editor's saved format), and named basics."""
    v = value.strip().lower()
    named = {".black": (0, 0, 0), "black": (0, 0, 0), ".white": (255, 255, 255), "white": (255, 255, 255)}
    if v in named:
        r, g, b = named[v]
        return f"rgba({r},{g},{b},1)"
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})", v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
        a = round(int(h[6:8], 16) / 255, 2) if len(h) == 8 else 1.0
        return f"rgba({r},{g},{b},{a:g})"
    m = re.fullmatch(r"rgba?\(([^)]+)\)", v)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]

        def channel(p: str) -> int:
            return round(float(p.rstrip("%")) * 255 / 100) if p.endswith("%") else int(p)

        r, g, b = (channel(p) for p in parts[:3])
        a = round(float(parts[3]), 2) if len(parts) == 4 else 1.0
        return f"rgba({r},{g},{b},{a:g})"
    return v


def _norm_value(group: str, value: str) -> str:
    if group == "colors":
        return _norm_color(value)
    v = re.sub(r"\s+", "", value.strip().lower())
    return v.removesuffix("px")


def test_elyx_design_is_layers_only():
    text = _elyx_text()
    assert ".tsx" not in text and ".jsx" not in text, "code component import found"
    assert "props:" not in text, "code component instance found"
    assert not re.search(r"^\s*import\s", text, re.MULTILINE), "import found; the strip design is one file"


def test_elyx_tokens_match_web_py_custom_properties():
    elyx = _elyx_tokens()
    assert set(elyx) == set(VAR_PREFIXES), f"unexpected token groups: {sorted(elyx)}"
    css = _css_tokens()
    # Wax-pencil tokens are a design-only annotation treatment (see the
    # sessionizeStrip doc in the .elyx file); the web page does not draw
    # wax loops yet, so they are deliberately not mirrored into :root.
    expected = {
        f"--ds-{VAR_PREFIXES[group]}-{token}": _norm_value(group, value)
        for group, tokens in elyx.items()
        for token, value in tokens.items()
        if not token.startswith("wax-pencil")
    }
    actual = {}
    for name, value in css.items():
        group = next((g for g, p in VAR_PREFIXES.items() if name.startswith(f"--ds-{p}-")), None)
        actual[name] = _norm_value(group, value) if group else value.strip().lower()
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    wrong = {k: (expected[k], actual[k]) for k in sorted(set(expected) & set(actual)) if expected[k] != actual[k]}
    assert not missing, f"design tokens missing from web.py: {missing}"
    assert not extra, f"web.py tokens not in the design: {extra}"
    assert not wrong, f"token value drift (design, web.py): {wrong}"


def test_every_strip_token_is_used_in_web_py():
    css = _css_tokens()
    used = set(re.findall(r"var\((--ds-[\w-]+)", SESSIONIZE_PAGE))
    unused = sorted(set(css) - used)
    assert not unused, f"custom properties declared but not used: {unused}"


def test_strip_rules_use_the_tokens_not_raw_values():
    lines = SESSIONIZE_PAGE.splitlines()
    want = {
        ".frame{": ("--ds-lengths-cell-width", "--ds-lengths-cell-height", "--ds-colors-cell-bg"),
        ".gap{": ("--ds-lengths-gap-width", "--ds-lengths-cell-height"),
        ".gap:hover{": ("--ds-colors-gap-hover-bg",),
        ".gap.drop": ("--ds-colors-gap-drop-bg",),
        ".marker{": ("--ds-lengths-marker-width", "--ds-colors-marker-cut"),
        ".range-row input{": ("--ds-lengths-name-box-width", "--ds-colors-field-bg"),
    }
    for selector, tokens in want.items():
        rule = next((line for line in lines if line.startswith(selector)), None)
        assert rule, f"missing strip rule {selector}"
        for token in tokens:
            assert f"var({token}" in rule, f"{selector} does not use {token}"
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rule), f"raw color in {selector}"


def _decl_blocks(text: str, prefix: str) -> list[str]:
    """Brace-balanced declaration blocks for layers named <prefix><digits>."""
    blocks: list[str] = []
    for m in re.finditer(rf"\b{prefix}\d+\s*=\s*(?:frame|text)\s*\{{", text):
        depth = 0
        for i in range(m.end() - 1, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[m.start() : i + 1])
                    break
    return blocks


def test_badge_and_caption_geometry_match_the_design():
    text = _elyx_text()
    # The wax-pencil redesign replaced absolute badges with header rows:
    # frame number at top-left via space-between + [2px, 4px] padding,
    # which is the visual equivalent of the page's left:4px;top:2px badge.
    headers = _decl_blocks(text, "header")
    assert headers, "no header layer in the design"
    for body in headers:
        assert "justify-content: .space-between" in body, "design header is not space-between"
        assert "padding: [2px, 4px]" in body, "design header padding is not [2px, 4px]"
    fno_rule = next(line for line in SESSIONIZE_PAGE.splitlines() if line.startswith(".frame .fno{"))
    assert "left:4px;top:2px" in fno_rule, f"web.py badge position drifted: {fno_rule}"
    # Every caption in the design centers its text.
    captions = _decl_blocks(text, "caption")
    assert captions, "no caption layer in the design"
    for body in captions:
        assert re.search(r"align-items:\s*\.center", body), "design caption is not centered"
    fdt_rule = next(line for line in SESSIONIZE_PAGE.splitlines() if line.startswith(".frame .fdt{"))
    # The export makes the caption a flex row with align-items:center; the
    # render keeps the date text at the left edge of that row.
    assert "display:flex;flex-direction:row;align-items:center" in fdt_rule, f"web.py caption layout drifted: {fdt_rule}"
    assert "text-align:center" not in fdt_rule, f"web.py caption should follow the export flex layout: {fdt_rule}"
