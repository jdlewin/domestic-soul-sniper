# Paper design hand-off — A3 scribble crosshatch

Self-contained HTML artboards for the Paper file `domestic-soul-sniper`
(<https://app.paper.design/file/01M9NY8D987AN5YKSSBNCZMWF9/Pa1>), sketch style A3.

| File | Paper artboard | What it holds |
|---|---|---|
| `marks-a3-scribble-crosshatch.html` | Marks A3 — scribble crosshatch | Proof stage with the A3 marks: pick, reject, focus, grade-selected |
| `grading-rows-a3.html` | Grading rows (A3) | Grading stage rows: film stock picker, grade tune sliders, select-for-grading marks |

Both are 1440x960 standalone documents. CSS and every mark are inline — no
external assets, no scripts, no fonts beyond the system stack. The marks are
inline SVG wobble strokes with a crosshatch band, so a single
`write_html (replace)` call per artboard reproduces them in Paper.

## Parts on both artboards

- Top bar: brand, shoot chip, proofs / grading / export tabs, links, progress.
- Mode bar: proof controls (filter, frame size, cull, clear flags, delete
  rejected, map) or grading controls (film stock, grade tune, selection actions).
- Sidebar: shoots list, import card, sidebar/inspector keybinds.
- Grid: sheet rows with a persisted separator (row index, GPS, tags, time
  arrow) and four tiles per row. Tile header carries stock + capture time +
  frame number; photo placeholder; marks drawn over the image.
- Inspector panel: frame or selection details, mark legend, keybinds.

## A3 marks

- pick — green scribble check, hatched along the strokes.
- reject — gray scribble X.
- focus — white corner brackets around the tile.
- grade-selected — green crosshatch perimeter box plus a checked `[x]` toggle.
- unchecked `[x]` toggle — dim box, present on every tile.

Grading labels match the real page in `src/domestic_soul_sniper/web.py` and
`tune.py`: film stock values `acros`, `acros-ye`, `acros-r`, `acros-g`,
`astia`, `pro-neg-hi`; tune defaults exposure 0.0, brightness 0, contrast 12,
black 0, highlights 10, shadows 8; action labels `refresh previews`,
`grade N selected`, `select visible`, `clear selection`,
`create shoot from selected`.

## Known gap

These were written from the GSD-277 notes and `web.py` without reading the
current Paper file. Expect one small adjustment when each artboard is pasted.
Crosshatch density on real Grading rows is the one open style question.
