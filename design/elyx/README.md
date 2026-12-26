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
elyx render design/elyx/screens/library.elyx --no-system-fonts -o library.png
elyx render design/elyx/screens/cull-proofs.elyx --no-system-fonts -o cull-proofs.png
```

Fonts are bundled under `design/elyx/fonts/` and declared with `use` in each
file that needs them: Oswald Medium (edge-print text) and JetBrainsMono NF
Regular (timecode text, SIL OFL, `OFL-JetBrainsMono.txt`). The check runs with
`--no-system-fonts`, so an undeclared family is a diagnostics warning.

The workflow writes `diagnostics.json`, `sessionize-strip.css`,
`sessionize-strip.rules.json` and the rendered PNGs (strip, strip board, library,
cull proofs) into `design/elyx/build/` (gitignored)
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
| `wax03`, `wax04` (the `wax03*` / `wax04*` stroke shapes) | `.wax` overlay on `.frame.selected` (one loop); `.frame.anchor` adds a second pass (`.wax2`) |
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
over the 90-minute threshold), frames 3–4 range-selected (frame 3 also the
anchor), frame 6 with no preview. Times are `2026-08-13 17:20` …
`2026-08-14 10:07`.

## Terms: marked, selected, anchor, wax-pencilled

"Marked" on its own is ambiguous in this codebase — three different states
get called by it — so use the qualified terms:

| Term | What it is | Where | Persistent? |
|---|---|---|---|
| **cull-marked** | The tri-state keep / reject / unmarked flag; keep copies a link into `selects/`, reject into `rejects/`. This is the `P`/`X`/`U` cull state and the `cstate` badge. | Cull page (`web.py` library grid) | Yes — stored on disk |
| **grade-selected** | The transient `[x]` set (Shift-click selects a run) used to choose frames for grading/preview; empty means "all non-rejected". | Cull page (`GRADE_SELECTED`) | No — page state only |
| **range-selected** | The transient sessionizer selection: every frame from the anchor through the Shift-clicked frame, inclusive. Sample: frames 3–4. | Sessionize strip (`SEL_START`…`SEL_END`) | No — reset on load |
| **anchor** | The first-clicked frame of a range selection; it stays fixed while Shift-click extends the range. Sample: frame 3 (also range-selected). | Sessionize strip (`ANCHOR`) | No |
| **wax-pencilled** | **A visual treatment, not a state.** The hand-drawn yellow-green grease-pencil loop drawn over a thumbnail, after the china-marker circles on a photographic contact sheet. Here it visualises *range-selected*: one loop per range-selected frame, a double loop (second pass inside the first) on the anchor. Never write it as a data flag. | Sessionize strip (`wax03`, `wax04`) | No — derived from range-selected/anchor |
| **split marker** | The orange bar in a *gap* between frames whose following range starts a new session. It marks a cut between frames, not a frame. | Sessionize strip (`.marker`) | Until confirmed |

So in the sample state: frames 3–4 are **range-selected** and therefore
**wax-pencilled** (frame 3 double-looped because it is the **anchor**); their
**cull-marked** state is unknown here — the sessionize API (`frame.dt`,
`frame.relative_path`, `proposed`) does not carry it, and nothing in this
strip should be read as a keep/reject mark.

### The wax-pencil treatment

`wax04` (single loop) and `wax03` (double loop, anchor) are built from
native shapes only — no imported asset, per the one-file rule above. Each
loop is **one continuous rectangular stroke — a single stroke per edge**,
slightly rotated, with translucent `wax-pencil` / `wax-pencil-deep` fills
and a light blur, so it reads as one china-marker pass around the frame
rather than a set of separate lines. Corners overshoot alternately (the
right stroke runs past the top, the bottom past the left, and so on), as a
hand-drawn loop does. The anchor's second pass is the same single stroke,
smaller and rotated the other way, inside the first. The old clean borders
(`accent-selected` blue, `accent-anchor` pale) and their tokens are gone.

In `web.py` these layers collapse to one overlay per selected frame. The
practical mapping is a `.wax` span inside `.frame` (absolutely positioned
over the thumbnail, `pointer-events:none`) whose loop is one inline SVG
drawn as a mask and tinted with `background: var(--ds-colors-wax-pencil)`
(so the token stays the single colour source); `.frame.anchor .wax` adds
the second pass via a `.wax2` span scaled/offset inside the first. The
single-stroke rectangle in the design is the spec for that SVG path.
