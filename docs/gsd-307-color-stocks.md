# GSD-307: Fuji color stock recipes — Velvia, Pro Neg Hi, Astia

Status: built on branch `agent/gsd-307`, cut from `origin/master` `94497c5`
and since merged with `origin/master` `cb1c9b0` (GSD-308 dual-variant grade).
The look is a taste call: this needs human approval or one tuning round
before merge.

## What changed

| Stock | Intent (one line, also the recipe's first line) | Recipe change |
|---|---|---|
| `velvia` | Velvia = punchy saturated color | New `recipes/rawtherapee/velvia.pp3` |
| `pro-neg-hi` | Pro Neg Hi = muted portrait color | `[HSV Equalizer] Enabled=true` added; curves unchanged |
| `astia` | Astia = soft color | `[HSV Equalizer] Enabled=true` added; curves unchanged |

- `velvia.pp3` follows the `astia.pp3` structure on top of
  `base-neutral-xe3`: same exposure curve, `[Black & White] Enabled=false`,
  and `[HSV Equalizer] Enabled=true` with a flat hue curve (no hue shift), a
  flat value curve (no brightness shift), and a flat saturation curve at
  `0.68` (raise saturation on every hue).
- `grade.py`: `velvia` added to `KNOWN_STOCKS`.
- `web.py`: `velvia` added to the film stock picker.
- `tests/test_session.py`: `test_stock_recipes_exist` now also checks that
  each color stock has its `[HSV Equalizer]` enabled and an intent header;
  new `test_velvia_recipe_is_registered_in_web_picker`.
- No engine changes. Samples were first rendered with the old single-stock
  stack (`base -> stock -> tune`). After the GSD-308 merge the color variant
  stack is `base -> color stock` only (the tune overlay is mono-only, by
  GSD-308 decision); `tests/test_dual_variant.py` asserts that stack, and a
  fresh `photo grade --color-stock velvia` run on `DSCF4374` still renders
  `graded/color/DSCF4374.jpg` with no engine change.

## Bug found: the two existing color stocks never rendered their look

`astia.pp3` and `pro-neg-hi.pp3` had `[HSV Equalizer]` curves but no
`Enabled=` line. RawTherapee treated that as off, so both stocks rendered the
same picture (the base exposure curve only), and customers would have been
paying for two names with one look. Measured on DSCF4374 (mean absolute pixel
difference at 240px wide, 0-255 scale):

| Compare | Mean abs diff | Meaning |
|---|---:|---|
| old astia vs old pro-neg-hi | 0.000 | identical output, look was inert |
| old astia vs same file with `Enabled=false` | 0.000 | missing flag = off |
| new astia (enabled) vs old astia | 2.858 | the look now applies |
| new astia (enabled) vs new pro-neg-hi (enabled) | 1.063 | the two stocks now differ |

The stock curves themselves were not retuned — only switched on.

## Samples and renders

Sample set: 10 Fuji X-E3 RAFs copied read-only from the NAS into local
scratch (`~/.hermes/profiles/chewie/cache/scratch/gsd-307/raw/`). NAS
originals were only read. Frames:
`2019-09-16T08-02-48`, `2021-10-01T17-38-11`, `2021-10-01T17-41-41`,
`2022-01-03T12-14-14`, `DSCF0900`, `DSCF0901`, `DSCF4374`, `DSCF4592`,
`DSCF4593`, `DSCF4629`.

Rendered through the real `photo grade --stock <stock>` command in three
scratch sessions (`session-astia`, `session-pro-neg-hi`, `session-velvia`):
10 full-size prints per stock (JPEG q95, `fast=False`) and 10 fast previews
per stock (q85, `fast=True`). `session-velvia-tune` proves the stack still
composes: with a `tune.pp3` added, each frame logs 3 merged procparams
(base, stock, tune) and 10 outputs land. No engine change.

Aggregate pixel stats over the 10 preview frames
(`docs/gsd-307-color-stats.json` has every per-frame number):

| Render | Mean luma | Mean saturation (chroma distance) | Pixels <=5 (shadow %) |
|---|---:|---:|---:|
| base (no stock) | 58.3 | 5.69 | 1.96 |
| astia (enabled) | 70.2 | 7.44 | 8.54 |
| pro-neg-hi (enabled) | 70.2 | 6.70 | 8.54 |
| velvia | 67.2 | 9.85 | 11.02 |

`velvia` is the most saturated and the most contrasty by a clear margin;
`pro-neg-hi` is the least saturated of the three; `astia` sits in between.
All three lift midtones versus base; the price is deeper shadows on the three
hard backlit / dim frames (`2021-10-01T17-38-11`, `2021-10-01T17-41-41`,
`2022-01-03T12-14-14`), where every stock's shadow-clip share rises.

Review images committed in `docs/gsd-307-samples/` (downscaled; the full
prints are ~200 MB and stay in scratch):
- `<stock>-sheet.jpg`: all 10 frames for one stock (5x2).
- `compare-<frame>.jpg`: base | astia | pro-neg-hi | velvia, left to right.

## Self-review

- **Velvia** reads as the punchy saturated look it should be: vivid yellows,
  reds and greens, clearly stronger than the other two on every frame looked
  at. Best frames are the mid-bright ones (`DSCF4374`, `DSCF4629`). Risk:
  saturated reds/yellows sit near the gamut edge, and shadows crush on the
  hard backlit frames. It reads as intentional film drama, not clean
  naturalism.
- **Astia** reads soft and slightly rosy: lifted midtones, gentle contrast,
  lively but restrained color. Presentable.
- **Pro Neg Hi** reads muted and slightly neutral/earthy: lower saturation
  than Astia, slightly firmer tone separation. Presentable as the quiet option.
- **Open for the human:** the flat 0.68 saturation push on Velvia is the
  aggressive setting. Tuning tried per-hue S curves between 0.54 and 0.65 and
  flat S curves at 0.60, 0.65, 0.68 and 0.75 on three test frames; the
  shipped recipe uses flat 0.68. If the backlit shadow crush on
  Velvia is too much, one tuning round can lower the curve or lift the value
  curve; do not change the numbers without that call.

## Reproduce

```bash
cd ~/Projects/domestic-soul-sniper
.venv/bin/python -m pytest -q          # 230 passed
~/.local/bin/ruff check src tests      # 42 errors, same count as origin/master
```

Scratch sessions used for the renders:
```
~/.hermes/profiles/chewie/cache/scratch/gsd-307/session-astia
~/.hermes/profiles/chewie/cache/scratch/gsd-307/session-pro-neg-hi
~/.hermes/profiles/chewie/cache/scratch/gsd-307/session-velvia
~/.hermes/profiles/chewie/cache/scratch/gsd-307/session-velvia-tune
```
