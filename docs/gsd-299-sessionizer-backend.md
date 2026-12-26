# GSD-299 — Sessionizer backend: ordered frames and time-gap shoot proposals

## What it does

Both the SD-card import and the NAS backlog start the same way: look at one
parent folder and answer two questions.

1. What are the frames here, in the order the camera took them?
2. Where does one shoot end and the next begin?

This issue builds that shared backend. It is strictly read-only on the source
folder: nothing is moved, renamed, tagged, deleted, or split.

## Frame record

`sessionize.build_frame_list(cfg, parent)` walks the folder (sub-folders
included) and returns one record per still frame. Formats: **RAF, CR2, NEF and
JPG** (`.jpg` and `.jpeg`), any letter case. Everything else (text files,
videos, notes) is ignored.

| Field | Meaning |
|-------|---------|
| `index` | 0-based position after sorting (capture order) |
| `name`, `stem` | file name and stem |
| `relative_path` | path under the parent folder |
| `source_path` | absolute path of the original (read-only) |
| `dt` | best capture time, ISO 8601 local time, seconds |
| `dt_source` | where that time came from: `exif`, `filename`, or `copy` |
| `size_bytes` | file size |
| `format` | `RAF`, `CR2`, `NEF` or `JPG` |
| `frame_class` | `raw` or `jpg` |
| `camera` | camera token from the camera notes (default `X-E3`) |

Capture time order of preference:

1. `exif` — `DateTimeOriginal`, else `CreateDate`.
2. `filename` — a dated name such as `20260813_172930_…`.
3. `copy` — the file's modified time, which is when it was copied.

The list is sorted by capture time, then relative path, so two frames with the
same second keep a stable order.

## Previews

`sessionize.extract_frame_previews(cfg, frames, preview_dir)` records
`preview: {path, width, height, method}` on each frame, or `preview: null`
plus a warning when there is none. It never raises for a missing preview.

Order of preference:

| `method` | How |
|----------|-----|
| `jpg` | A JPG frame is its own preview; it is copied into the cache folder. |
| `embedded` | exiftool `PreviewImage` (RAF, CR2, NEF) through `proof.extract_previews`. |
| `jpg-from-raw` | exiftool `JpgFromRaw`, for raws with no `PreviewImage` (common on NEF). |
| `rt-fallback` | RawTherapee, only for raws with no embedded preview, with the same recipe the proof flow uses (`base-neutral-xe3`, quality 85, fast). Only when `rawtherapee-cli` is configured or on PATH. |

Preview pixel size is read from the JPEG header with `proof.jpeg_dimensions`,
so no external image tool is needed. Sizes vary wildly by camera; they are
recorded, not normalised.

Where the previews go: the work/cache folder, never the source folder. Default
is `~/.local/share/domestic-soul-sniper/sessionize-previews/<hash of source
path>`; override with `--work-dir`. A work dir inside the source folder is
refused (`ValueError`).

## Gaps and split proposals

`sessionize.time_gaps(frames, gap_minutes)` measures the time between every
pair of neighbouring frames and returns all gaps, largest first, each with
`rank`, `gap_seconds`, `gap_minutes`, `after_index`, `split_index` (the frame
a split would start at), `after_dt`, `before_dt` and `above_threshold`.

`sessionize.split_proposals(frames, gap_minutes)` returns the gaps above the
threshold, largest first, ranked 1..n. These are proposals only.

- Threshold default: **90 minutes** (`DEFAULT_GAP_MINUTES = 90.0`). The X-E3
  has no GPS, so elapsed time is the only grouping signal a lunch break or a
  drive shows up in. This number is a starting point, not a rule — JD sets it.
- Configurable three ways: `photo sessionize-frames --gap-minutes N`, the
  config key `sessionize_gap_minutes: 90` in `config.yaml`, or the
  `gap_minutes` query parameter on the web endpoints.
- A gap exactly equal to the threshold is **not** a split; it has to be
  strictly larger.
- Nothing splits on its own: `auto_split` is always `false`. A human
  confirms the boundaries (see GSD-300 for creating the sessions).

Note: GSD-300's page used 4 hours until this issue. It now uses the same
90-minute default on purpose, so the page and the backend agree. Both docs
were updated (`docs/gsd-300-sessionizer.md`, `README.md`).

## JSON output both ways

### Command line

```text
photo sessionize-frames <folder> [--gap-minutes N] [--work-dir DIR]
                        [--no-previews] [--no-rt-fallback] [--json]
```

With `--json` it prints the payload below. Without it, a plain-text table of
the same facts (frames, preview sizes, ranked gaps, `PROPOSED SPLIT` marks).

### HTTP (`photo web`)

- `GET /api/sessionize/frames?path=<folder>[&gap_minutes=N][&previews=0|1]` —
  the full GSD-299 payload (same JSON as the CLI `--json`). Folder must be
  under an allowed root (`~/Pictures`, `/run/media`, `/mnt`, `/tmp`,
  `/Volumes`).
- `GET /api/sessionize?path=<folder>[&gap_minutes=N]` — the GSD-300 page
  endpoint. Since GSD-333 it returns the same frame list as
  `GET /api/sessionize/frames` and the CLI `photo sessionize-frames` (RAF, CR2,
  NEF and JPG, capture order), plus the ranked `gaps`, the ranked `proposals`,
  and `gap_minutes` / `gap_hours`. The page's frame numbers and the create
  path's range indexes come from this one list, so a JPG card works like a RAF
  card.

### Payload

```text
{
  "source": "/abs/folder",
  "count": 10,
  "gap_minutes": 90.0,
  "threshold_seconds": 5400,
  "work_dir": "...", "preview_dir": "...",
  "frames": [...],
  "gaps":     [ {rank, gap_seconds, gap_minutes, after_index, split_index,
                 after_dt, before_dt, above_threshold}, ... ],
  "proposals":[ {rank, ...same fields...}, ... ],
  "counts": {"frames", "previews", "no_preview", "gaps", "proposals"},
  "warnings": ["no preview for ..."],
  "auto_split": false
}
```

## Tests

`tests/test_sessionize_frames.py` builds a synthetic card: 3 bursts in one
day (09:00, 13:10, 17:29), 10 frames mixing RAF, CR2, NEF and JPG, one nested
`DCIM/100FUJI` folder, one filename-dated frame with no exif, one copy-time
frame with no date at all, and a notes file that must be ignored. A stub
exiftool and a stub preview extractor stand in for camera files.

It checks:

- capture order across the mixed formats, and each frame's fields;
- capture-time source labels: `exif`, `filename`, `copy`;
- preview sizes and methods: `embedded`, `jpg-from-raw`, `jpg`, `rt-fallback`,
  and `preview: null` + warning when there is none;
- RawTherapee runs only for raws with no embedded preview;
- all gaps ranked largest first, and the 2 largest gaps come back as the 2
  proposals (split after frames 3 and 6 of the fixture);
- threshold edges: exactly 90 minutes is not a split, one second more is;
  zero and negative gaps are never proposed;
- two files with the same stem do not overwrite each other's preview;
- a work dir inside the source folder is refused;
- the source tree is byte-identical before and after;
- the CLI (`--json` and plain text) and both HTTP endpoints return the same
  JSON; the config key round-trips and defaults to 90.
