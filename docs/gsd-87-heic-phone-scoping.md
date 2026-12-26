# GSD-87 — HEIC/phone pipeline, advanced retouching (scoping notes)

**State:** phone half built on branch `agent/gsd-87` (HEIC import, ffmpeg
proofs, colour-only grade, ffmpeg web export). Retouching is still not built
and stays a separate job.

## What the ticket says

One line in PLAN.md ("Out of scope (lean v1)"): *HEIC/phone pipeline,
advanced retouching*. That is two unrelated jobs, and the plan says it stays
in the backlog until JD gives it a shape. The 2026-12-17 triage comment says
the same thing: reframe into a scoped issue before work starts.

## What the code does today

- Import only takes Fuji raw files. `import_card.py:17` matches `.raf`
  only, and `list_source_rafs()` is the entry filter, so a phone folder
  never becomes a session.
- Proof and grade go through RawTherapee (`engines/rawtherapee.py`), which
  does not open HEIC. There is no HEIC decode path anywhere in `src/`.
- Thumbnails and print/web export already fall back to ImageMagick or
  macOS `sips` (`thumbs.py:180-185`, `export.py:18`). Both can read HEIC.
- The library side already knows about HEIC files. `catalog.py:312-313`
  gives them their own `heic` class, the audit grid filters on `heic`
  (`web.py:459`), and the NAS inventory counted about 13.5k HEIC files.
  So they are visible in the catalog but cannot be developed.
- "Advanced retouching" has no home in the repo at all. The only edit
  engine is a global PP3 profile; there is no healing, cloning or local
  adjustment support.

## What the code did before this build

(Listed above under "What the code does today" — kept as the starting
point for the record.)

## The decision taken (2026-12-23, Larry's plan comment)

The phone photo half only, in three steps:

1. Import takes HEIC folders (the iPhone photo format).
2. Proofs come from `ffmpeg` (replaced the original macOS-only `sips`
   plan on 2026-12-26 — ffmpeg is available on every machine we touch,
   Mac and Linux alike, and decodes HEIC tile grids correctly).
3. Export web and print.

Phone photos stay colour for now. Retouching is a separate, bigger job.

## What is built (branch `agent/gsd-87`)

- **Import** (`import_card.py`): `list_source_rafs()` now also accepts
  `.heic` / `.heif`, so a phone folder becomes a normal session and keeps
  the source extension in `raw/` (e.g.
  `20261222_090000_iPhone-15-Pro_IMG_0001.HEIC`). `Session.list_raws()`
  lists `RAW_SUFFIXES = (".RAF", ".HEIC", ".HEIF")`. JPG is deliberately
  not matched: Fuji cards carry a camera JPG next to each RAF and taking
  both would double every camera frame.
- **Proof** (`proof.py`): `convert_phone_photo()` decodes HEIC/HEIF to a
  JPEG with `ffmpeg` (plain first-frame decode, then a no-upscale resize
  to max 2048 px on the long edge). Camera RAFs still use the embedded
  preview path. A missing `ffmpeg` raises one clear error.
- **Grade** (`grade.py`): `run_grade()` sends phone files to `ffmpeg`
  straight to a full-res colour JPEG in the colour variant folder;
  RawTherapee never sees them. A phone-only session therefore lands one
  file per frame in `graded/color/` (dual layout) or `graded/` (legacy
  single-look layout). `run_preview()` does the same for phone frames.
- **Export** (`export.py`): print is the graded JPEG copy as before; web
  resize now falls back to `ffmpeg` (`_resize_long_edge_ffmpeg`) when
  ImageMagick is missing. Before this, web files were full-res copies
  with a warning.
- **Tests** (`tests/test_phone_pipeline.py`): fake-ffmpeg unit tests for
  import, proof, colour-only grade and export, plus a real-ffmpeg
  end-to-end HEIC test that is skipped where `ffmpeg` (or its HEVC
  encoder) is absent.

## Open questions / blockers

- **HEIC decode needs ffmpeg.** Resolved 2026-12-26: ffmpeg decodes HEIC
  correctly (including tile grids and display rotation) on macOS and
  Linux alike, so the phone steps run anywhere ffmpeg is installed.
  Note ffmpeg output carries no EXIF; proof metadata is re-applied by
  `tag_proof_metadata` downstream.
- **JPEG-only phone folders are not imported.** Many phone exports are
  plain JPG. If JD wants them, an explicit `--phone` import flag is the
  safe way (auto-matching JPG would double camera cards).
- **Phone default look fields:** a phone session still records the normal
  defaults (`stock=acros`, `color_stock=pro-neg-hi`). The grade step
  ignores `stock` for phone files, so they stay colour. Worth tidying if
  phone sessions become common.
- Retouching has no home in the repo; needs its own ticket and scope.
- Proof long edge for phone files is 2048 (same number as the web export
  edge). JD to pick a different size if wanted.

## Cost guess (kept from scoping)

Option 1 was the day-sized slice and is the one built. Options 2 (phone
look) and 3 (retouching) remain open.
