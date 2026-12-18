"""GSD-277: the Paper artboard HTML in design/paper/ must stay in step with the app.

The two files are pasted into Paper with one write_html call each, so they have
to be self-contained and must carry the same controls the real page has:
film stock picker, grade tune sliders, select-for-grading marks (web.py + tune.py).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from domestic_soul_sniper import tune
from domestic_soul_sniper.web import PAGE

DESIGN = Path(__file__).resolve().parents[1] / "design" / "paper"
MARKS = DESIGN / "marks-a3-scribble-crosshatch.html"
GRADING = DESIGN / "grading-rows-a3.html"

# Whatever Paper accepts in one write_html call: no links, scripts, or remote files.
EXTERNAL_REF = re.compile(r"https?://|<link\b|<script\b|\bsrc=", re.IGNORECASE)


def _read(path: Path) -> str:
    assert path.is_file(), f"missing Paper artboard file: {path}"
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", [MARKS, GRADING])
def test_artboard_is_self_contained_html(path: Path) -> None:
    html = _read(path)
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert "</html>" in html
    assert not EXTERNAL_REF.search(html), "artboard pulls an external resource"
    # green accent, new top bar, inspector panel
    assert "#8fbf8f" in html
    assert 'class="topbar"' in html
    assert 'class="inspector"' in html
    # marks are inline SVG scribbles (round caps, not icons or fonts)
    assert "<svg" in html
    assert 'stroke-linecap="round"' in html


def test_marks_artboard_names_the_locked_style_and_every_mark() -> None:
    html = _read(MARKS)
    assert "A3" in html
    assert "scribble crosshatch" in html.lower()
    for mark in ("pick", "reject", "[x] toggle"):
        assert mark in html, f"mark legend is missing {mark!r}"


def test_grading_rows_stock_picker_matches_web_page() -> None:
    html = _read(GRADING)
    assert "film stock" in html
    stock_select = re.search(
        r'<select id="stock".*?</select>', PAGE, re.DOTALL
    )
    assert stock_select, "web.py has no film stock picker to mirror"
    stocks = re.findall(r'<option value="([a-z-]+)"', stock_select.group(0))
    assert stocks == [
        "acros",
        "acros-ye",
        "acros-r",
        "acros-g",
        "astia",
        "pro-neg-hi",
    ]
    assert stocks[0] in html


def test_grading_rows_tune_sliders_match_tune_params() -> None:
    html = _read(GRADING)
    sliders = re.findall(
        r'<label class="sliderctl">([a-z]+).*?<output>(-?[0-9.]+)</output>',
        html,
        re.DOTALL,
    )
    assert [name for name, _ in sliders] == list(tune.PARAMS)
    for name, shown in sliders:
        assert float(shown) == tune.defaults()[name], f"{name} default drifted"


def test_grading_rows_keep_the_grade_selection_parts() -> None:
    html = _read(GRADING)
    assert "select visible" in html
    assert "clear selection" in html
    assert "create shoot from selected" in html
    assert "Shift-click" in html
    assert "frames selected" in html
