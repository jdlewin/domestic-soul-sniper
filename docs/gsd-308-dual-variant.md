# GSD-308: dual-variant grade and export (mono Acros + color)

Status: implemented on `agent/gsd-308` (2026-12-18).
Scope note: this lands after the catalog/culling/sessionizer epic; GSD-291..302
are untouched except `sessionize._create_referenced` (new sessions take the
configured color stock).

## Decisions

**Tune overlay is mono-only.** `tune.yaml` / `tune.pp3` was tuned against the
Acros proofs. The mono grade is `base-neutral-xe3 + session.stock (acros) +
tune.pp3`; the color grade is `base-neutral-xe3 + session.color_stock` and
never sees tune. Same rule in `photo web` tune previews. Pinned by
`tests/test_dual_variant.py::test_dual_variant_grade_export_meta_and_purge`
(asserts the exact PP3 stacks passed to the grade step per variant).

**Folder layout lives in one function.** `Session.variant_rel_dir(kind,
variant)` returns `<kind>/<variant>` for dual sessions and the flat `<kind>`
folder for legacy sessions. The pending Plex layout decision (GSD-304) changes
that function and nothing else.

**Legacy means "no color_stock in session.yaml".** `Session.color_stock` is
`None` for existing sessions; they keep the flat folders and one stock. New
sessions get `color_stock` from config (`pro-neg-hi` default), overridable per
session with `photo import --color-stock` / `photo grade --color-stock`.
`--color-stock none` keeps a session single-stock.

**Legacy count keys keep their meaning.** `graded`, `export_print`,
`export_web` = number of frames with an output. Per-variant file counts are
`graded_mono`, `graded_color`, `export_print_mono`, `export_print_color`,
`export_web_mono`, `export_web_color`.

**Velvia recipe.** `recipes/rawtherapee/velvia.pp3` was authored to make
`velvia` selectable: same structure as `astia.pp3` / `pro-neg-hi.pp3` with
Contrast=16 and raised HSV saturation/velocity curves (0.62–0.72 S curve).
Not yet eyeballed on a real frame; it is a starting point, not a tuned look.

## Layout

```
graded/mono/<stem>.jpg            graded/color/<stem>.jpg
export/print/mono/<stem>_print.jpg    export/print/color/<stem>_print.jpg
export/web/mono/<stem>_web.jpg        export/web/color/<stem>_web.jpg
```

Legacy sessions (no `color_stock`): `graded/`, `export/print/`,
`export/web/` exactly as before.

## Verification

`pytest -q` → 214 passed (8 new in `tests/test_dual_variant.py`). The new tests
use a stand-in RawTherapee step, a stand-in resize, and a recording exiftool,
so they run on Linux with no binaries installed. They cover: both variants
graded with their own stacks, tune mono-only, meta reaching all four graded
files, strip + identity restamp over all 8 exports, reject manifest + purge
removing both variants, legacy flat layout and exact legacy manifest dict,
color-stock choices/validation, preview variants, web `_view_dir`/`_items`,
import color_stock resolution, and CLI flag parsing.

CLI smoke on 2026-12-18 (this Mac, scratch session, fake rawtherapee-cli /
magick / exiftool shims on PATH, real `photo` CLI): import (2 frames) → grade
→ meta (keyword + GPS) → export → status printed
`variants: graded mono=2 color=2  print mono=2 color=2  web mono=2 color=2`;
mono grade log stack `base-neutral-xe3,acros,tune`, color stack
`base-neutral-xe3,pro-neg-hi`; exiftool log showed 4 graded files tagged
(meta), 8 outputs stripped, 8 restamped; rejecting DSCF5002 removed 7 files
(raw + 2 graded + 2 print + 2 web) and left the keeper's 6 JPEGs; a legacy
`--color-stock none` session produced flat `graded/` and `export/{print,web}/`.
