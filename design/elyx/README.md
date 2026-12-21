# Elyx design source — Sessionizer strip (GSD-309)

One file: `sessionize-strip.elyx`. It designs only the block under the
Sessionize header: the thumbnail strip in capture order, the split markers in
the gaps, and one name box per range. Native Elyx layers and tokens only — no
code components, nothing runs on file open.

`elyx.json` makes this folder its own Elyx project root, so the CLI does not
index the Python repo around it.

## Running the CLI

The Elyx CLI has no Intel Mac build. On this Mac it cannot run. The free Linux
build (Node 24, Ubuntu 24.04) runs in `.github/workflows/elyx.yml`:

```bash
npm install --global --include=optional @elyx-design/cli
elyx -V
elyx diagnostics design/elyx
elyx css design/elyx/sessionize-strip.elyx --ref sessionizeStrip --prefix ds
elyx render design/elyx/sessionize-strip.elyx --ref sessionizeStrip --no-system-fonts -o out.png
elyx render design/elyx/sessionize-strip.elyx --no-system-fonts -o board.png
```

The workflow writes `diagnostics.json`, `sessionize-strip.css`,
`sessionize-strip.rules.json` and two PNGs into `design/elyx/build/` (gitignored)
and uploads them as the `elyx-sessionize-strip` artifact.

## From the design to web.py

`src/domestic_soul_sniper/web.py` builds the page as one inline HTML/CSS string
(`SESSIONIZE_PAGE`), so the design maps to selectors, not to new files:

| Elyx layer | web.py selector |
|---|---|
| `sessionizeStrip` | `#strip-wrap` + `#ranges` |
| `stripWrap` / `stripRow` | `#strip-wrap` / `#strip` |
| `frame01` … `frame10` | `.frame` (one per frame, `data-n`) |
| `thumb01` … `thumb10` | `.frame` (canvas, `img`, `.noimg`) |
| `badge01` … `badge10` | `.frame .fno` |
| `caption01` … `caption10` | `.frame .fdt` |
| `gapAfter01` … `gapAfter09` | `.gap` (`data-gap`) |
| `splitMarker04`, `splitMarker08` | `.marker` |
| `rangeRow1` … `rangeRow3` | `.range-row` |
| `rank1` … `rank3` | `.range-row .ranks` |
| `nameBox1` … `nameBox3` | `.range-row input` |
| `metaText1` … `metaText3` | `.range-row .rmeta` |

Token groups `colors` and `lengths` in the `.elyx` file become the
`--ds-colors-*` and `--ds-lengths-*` custom properties in the page's `:root`
block, matching `elyx css --prefix ds`. `tests/test_sessionize_design_tokens.py`
fails if the two token sets drift apart — names AND values (colors are compared
after normalizing hex / rgba spelling), and it also checks the badge offset
(left 4px, top 2px) and centered caption text on both sides.

`gap-hover-bg` and `gap-drop-bg` are interaction states (gap hover, gap drop
while dragging a split). They are tokens rather than drawn layers in the static
sample, so the page and the design still share one value for them.

The strip CSS in `web.py` is now the exported stylesheet mapped through the
table above: the export's per-index repeats (`.frame01`..`.frame10`,
`.gapAfter01`..`.gapAfter09`, `.rangeRow1`..`.rangeRow3`) collapse into one
shared class each, and the wrappers carry the export class names
(`stripWrap`, `stripRow`, `rangeList`). Page-only wiring stays: cursor,
hover/drop states, wrapping, overflow ellipsis, and font-family (the export
does not emit a font family). The snapshot used for the swap is committed in
`design/elyx/export/` (from Actions run 50915969813).

## Sample state in the file

Ten frames in capture order, 3 ranges, splits after frame 4 and frame 8 (gaps
over the 90-minute threshold), frame 3 anchor, frame 4 selected, frame 6 with
no preview. Times are `2026-08-13 17:20` … `2026-08-14 10:07`.
