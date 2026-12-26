# GSD-309 — Elyx design trial on the Sessionizer strip

Spike, timeboxed. One screen block, measured cost, keep/drop recommendation at
the end. Scope is the strip block only: thumbnails in capture order, split
markers, one name box per range.

## What was built

| File | What it is |
|---|---|
| `design/elyx/sessionize-strip.elyx` | The design source. Native layers and tokens only. No code components, no imports, nothing executes on open. |
| `design/elyx/elyx.json` | Makes `design/elyx` its own Elyx project root (minimal: name + `files.include`). |
| `design/elyx/README.md` | How to run the CLI, and the layer → `web.py` selector map. |
| `.github/workflows/elyx.yml` | Ubuntu 24.04 + Node 24 + `@elyx-design/cli`: diagnostics (must exit 0), `elyx css --prefix ds`, `elyx render` PNGs, artifact upload. |
| `src/domestic_soul_sniper/web.py` | The strip block CSS in `SESSIONIZE_PAGE` now carries the design's tokens as `--ds-color-*` / `--ds-length-*` custom properties. Wiring (JS, ids, classes, data attributes) unchanged. |
| `tests/test_sessionize_design_tokens.py` | Guards the two sides: no code components in the `.elyx`, token groups match the page's custom properties, every token is used, key rules read their sizes and colors from tokens. |

## Sample state in the design

Ten frames in capture order (1 = `2026-08-13 17:20` … 10 = `2026-08-14 10:07`),
3 ranges with splits after frame 4 and frame 8 (both gaps over the 90-minute
threshold), frame 3 anchor, frame 4 selected, frame 6 with no preview.

## Machine path

The Elyx CLI 1.0.2 ships `darwin-arm64`, `linux-x64`, `linux-arm64` and
`win32-x64`; the npm launcher picks one optional package. This Mac is
`x86_64` on macOS 13.7.8, so the CLI cannot run here: `@elyx-design/cli-darwin-arm64`
holds a Mach-O arm64 binary and nothing else exists for Intel macOS. No
container runtime or Linux host was reachable from this session either, so the
GitHub Actions job is the machine that checks, exports and renders. It needs no
Elyx account and no Pro plan.

## Round 2 fixes (Whistler review)

- Drift test now compares token values, not just names (normalized hex/rgba),
  plus badge offset and caption centering on both sides.
- Page matched to design: `.frame .fno` moved to top 2px / left 4px; `.frame
  .fdt` text centered.
- Gap hover and gap drop colors promoted to tokens (`gap-hover-bg`,
  `gap-drop-bg`) instead of raw hex in `web.py`.
- Workflow paths widened to include `src/domestic_soul_sniper/web.py` and the
  token test, so a page-only change still runs the Elyx checks.

## What is verified here, and what is not

Verified on this Mac:

- `pytest -q`: 243 passed (238 before the spike, plus 5 design/token guards).
- `ruff check src tests`: 42 findings, all pre-existing (same count on `HEAD`).
- The `.elyx` file is structurally sound: braces balance, 97 declarations, no
  duplicate names, every `children` entry declared in its scope, every token
  reference resolves. The token and geometry values in `web.py` match the
  token groups and dimensions in the `.elyx` file.
- `.github/workflows/elyx.yml` parses as YAML.

Not verified yet — needs the first Actions run:

- `elyx diagnostics design/elyx` exit code and report.
- `elyx css` output: how many rules it emits, how much of the page's CSS the
  export would supply verbatim, and the class names it picks (one per layer,
  so wiring needs a naming pass).
- `elyx render` PNGs, and whether a render catches layout slips that reading
  the source would not.

## Round 3 — export swap (Actions run 50915969813)

The GitHub Actions job ran green on Ubuntu 24.04 / Node 24 (`conclusion:
success`). Snapshot committed under `design/elyx/export/`:

- `diagnostics.json`: 0 errors, 0 warnings.
- `sessionize-strip.css`: 96 rules, 23 `--ds-*` custom properties referenced.
- `sessionize-strip.rules.json`: same 95 layer rules as structured data.
- `sessionize-strip.png` and `sessionize-strip-board.png`: rendered strip.

`web.py` now carries the exported rules mapped through the README table:
`.stripWrap`, `.stripRow`, `.rangeList` used as-is; `.frame01`..10,
`.gapAfter01`..09, `.rangeRow1`..3 collapsed to shared classes. Token names
were aligned to the export (`--ds-colors-*`, `--ds-lengths-*`).

Honest export share (script over the final block):

- 98 of 128 declarations (76.6%) are the export verbatim after the selector map.
- 23 of 26 tokens are referenced by the export CSS. The other 3
  (`gap-hover-bg`, `gap-drop-bg`, `marker-inset`) exist in the `.elyx` token
  blocks but the export emits a literal `6px` for marker inset and no rules
  for the two interaction states.
- The 30 page-only declarations are: cursor/position, hover and drop states,
  flex-wrap, stripRule as border-bottom, root page background, ellipsis
  overflow, display/object-fit for images, min-width on the input, and
  font-family (the design carries no font family, so the export emits none).

Fidelity note: the render shows the date caption left-aligned inside the
cell, so the export's caption flex rule (`align-items:center`) replaces the
round-2 `text-align:center` page fix; the page now matches the render. The
export also has no font-weight on the badge text, so the round-1 `600` was
dropped.

## Measurement table (filled from the green Actions run)

| Measure | Value |
|---|---|
| Wall-clock for the design + CSS transcription | rounds 1-2: see the issue comments; round 3 swap: ~8 min |
| Total tokens | not metered in this shell; wall-clock only |
| Design iterations | 1 design round + 1 fix round; round 3 is CSS integration, no design edit |
| Diagnostics | 0 errors, 0 warnings (run 50915969813) |
| CSS rules exported | 96 rules, 23 token variables |
| Export vs hand-written CSS in `web.py` | 98/128 declarations (76.6%) from export verbatim; 23/26 tokens referenced by export |
| Renders | sessionize-strip.png + sessionize-strip-board.png (committed in design/elyx/export/) |

## How to read the result

`elyx css` writes one class per rendered layer. The page keeps its ids and
class names, so the exported stylesheet is a source to diff against, not a
drop-in file. Count the rules that match the page's selectors after renaming,
plus token custom properties that line up 1:1 — that ratio is the honest
"export share".

## Decision gate

Keep only if design iteration plus agent render-check measurably beats building
from a written brief. Drop otherwise, with no sunk cost.
