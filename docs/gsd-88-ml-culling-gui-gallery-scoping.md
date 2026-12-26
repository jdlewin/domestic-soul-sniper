# GSD-88 — ML culling, full GUI, client gallery uplink (scoping notes)

**State:** waiting on a scope decision from JD. Nothing built yet.

## What the ticket says

One line in PLAN.md ("Out of scope (lean v1)"): *ML culling, full GUI,
client gallery uplink*. That is three different jobs in one title. The
plan says it stays in the backlog until JD gives it a shape, and the
December 17 triage comment says the same: split it before any work starts.

## What the code does today

- **A web interface already exists.** `web.py` is the running local site.
  It has a library view over the whole catalog, an "On This Day" view, a
  filmstrip grid, proofs, grading and export screens, plus a command box
  to jump between them. The agent CLI (`photo ...`) drives the same steps.
  So "full GUI" is mostly already there. What is missing is polish, not a
  program.
- **Culling by hand exists.** Every catalog row can carry a mark, either
  keep or reject, with a time and a note of where it was made
  (`catalog.py`, `set_cull_mark`). The library and On This Day views write
  those marks, and new sessions start with their selects and rejects
  filled from them (GSD-321).
- **Culling by machine does not exist.** Nothing in `src/` scores a photo
  for sharpness, eyes closed, blur or duplicates-as-a-suggestion. The
  only duplicate tool is exact-file matching (`dupes.py`, GSD-295).
- **Client gallery uplink does not exist.** There is no share link, no
  viewer page for other people, no upload to a gallery service. `sync.py`
  copies sessions to the NAS for backup, which is a different job.
- **No image library is installed.** Dependencies are PyYAML and
  timezonefinder. Thumbnails and exports shell out to ImageMagick or to
  macOS `sips` (`thumbs.py`, `export.py`). Any new image scoring has to
  work that way too, or add a dependency (a billable decision).

## The three jobs, split apart

| Slice | What it is | Size guess | Notes |
|-------|------------|-----------|-------|
| A. ML culling | A scored list: sharpness/blur first, shown as suggestions | 1–1.5 days | Suggestions only. A person still marks keep or reject. |
| B. Full GUI polish | Finish the web screens: keyboard flow, cull marks from the grid, speed on big months | 1–2 days | The base is there. This is finishing, not building. |
| C. Client gallery uplink | Publish chosen photos to a page other people can open | 2–4 days | Needs a host decision (NAS, a paid gallery, a static folder) and a privacy decision. |

The 1.5h estimate on the ticket fits a scoping note like this one, not the
three slices. Slice C alone is bigger than the whole original estimate.

## Suggested first slice

Start with **A, machine culling as a suggestion**. It needs no new
service and no money. Score each proof JPEG with ImageMagick (a blur
score from the variance of a Laplacian edge filter, which is a standard
trick and needs no new library). Store the score on the catalog row.
Show a "sort by sharpness" option and a "looks soft" badge in the library
view. Never auto-reject. Risks: ImageMagick may lack the filter on this
machine (fall back to `sips` or skip scoring), and a blur score is a hint,
not a judge, so the wording in the UI matters.

## Decisions JD needs to make

1. Which slice first: A, B or C? (Recommend A.)
2. For C, where do client galleries live, and who is allowed to see them?
3. Are we willing to add a Python image library dependency, or keep
   shelling out to ImageMagick and `sips`?
4. Should the three slices become three separate Linear issues, replacing
   GSD-88?

## Work done so far

First slice **A (machine culling as a suggestion)** is built on branch
`agent/gsd-88`:

- Catalog schema v5 adds `sharpness`, `sharpness_at`, `sharpness_backend`
  on each row; `sharpness.py` scores a proof or preview (ImageMagick first,
  ffmpeg fallback because ImageMagick is not installed on this Mac).
- `photo catalog sharpness` scores a filtered batch with `--limit`; failures
  are reported per row. Scoring never changes a cull mark.
- Library `/api/library` takes `sort=softest|sharpest`, returns
  `looks_soft` from `sharpness_soft_threshold` (config, default 100.0) and
  the page shows a **looks soft** badge plus a sort select.
- Snapshots carry scores; newest `sharpness_at` wins on merge.

Decision still needed from JD: the soft threshold default (100.0 is a guess
from real proof scores 47-570 on this machine). Slices B (GUI polish) and C
(client gallery uplink) are untouched.
