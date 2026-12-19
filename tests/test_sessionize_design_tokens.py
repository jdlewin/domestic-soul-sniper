"""GSD-309: the Sessionizer strip CSS and its Elyx design share one token set.

The strip block in web.py is transcribed from design/elyx/sessionize-strip.elyx
because the Elyx CLI has no Intel Mac build. These tests keep the two files
from drifting apart, and keep the .elyx file free of code components.
"""

import re
from pathlib import Path

from domestic_soul_sniper.web import SESSIONIZE_PAGE

ROOT = Path(__file__).resolve().parents[1]
ELY = ROOT / "design" / "elyx" / "sessionize-strip.elyx"
VAR_PREFIXES = {"colors": "color", "lengths": "length"}


def _elyx_text() -> str:
    return ELY.read_text(encoding="utf-8")


def _elyx_tokens() -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for name, body in re.findall(r"^(\w+)\s*=\s*tokens\s*\{(.*?)^\}", _elyx_text(), re.DOTALL | re.MULTILINE):
        groups[name] = re.findall(r"^\s*([\w-]+)\s*:", body, re.MULTILINE)
    return groups


def _css_tokens() -> dict[str, str]:
    block = re.search(r":root\{(.*?)\}", SESSIONIZE_PAGE, re.DOTALL)
    assert block, "SESSIONIZE_PAGE has no :root token block"
    return dict(re.findall(r"(--ds-[\w-]+)\s*:\s*([^;]+);", block.group(1)))


def test_elyx_design_is_layers_only():
    text = _elyx_text()
    assert ".tsx" not in text and ".jsx" not in text, "code component import found"
    assert "props:" not in text, "code component instance found"
    assert not re.search(r"^\s*import\s", text, re.MULTILINE), "import found; the strip design is one file"


def test_elyx_tokens_match_web_py_custom_properties():
    elyx = _elyx_tokens()
    assert set(elyx) == set(VAR_PREFIXES), f"unexpected token groups: {sorted(elyx)}"
    css = _css_tokens()
    expected = {
        f"--ds-{VAR_PREFIXES[group]}-{token}" for group, tokens in elyx.items() for token in tokens
    }
    assert set(css) == expected, (
        f"design/web.py token drift: missing={sorted(expected - set(css))} "
        f"extra={sorted(set(css) - expected)}"
    )


def test_every_strip_token_is_used_in_web_py():
    css = _css_tokens()
    used = {m for m in re.findall(r"var\((--ds-[\w-]+)\)", SESSIONIZE_PAGE)}
    unused = sorted(set(css) - used)
    assert not unused, f"custom properties declared but not used: {unused}"


def test_strip_rules_use_the_tokens_not_raw_values():
    lines = SESSIONIZE_PAGE.splitlines()
    want = {
        ".frame{": ("--ds-length-cell-width", "--ds-length-cell-height", "--ds-color-cell-bg"),
        ".gap{": ("--ds-length-gap-width", "--ds-length-cell-height"),
        ".marker{": ("--ds-length-marker-width", "--ds-color-marker-cut"),
        ".range-row input{": ("--ds-length-name-box-width", "--ds-color-field-bg"),
    }
    for selector, tokens in want.items():
        rule = next((line for line in lines if line.startswith(selector)), None)
        assert rule, f"missing strip rule {selector}"
        for token in tokens:
            assert f"var({token})" in rule, f"{selector} does not use {token}"
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rule), f"raw color in {selector}"
