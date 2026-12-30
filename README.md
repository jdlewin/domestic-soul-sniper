# domestic-soul-sniper

Agent-assisted toolkit for Fujifilm X-E3 monochrome photography: import RAF, proof, ACROS grade, metadata, export JPEGs.

## Status

Lean v1 is **implemented**. See [PLAN.md](./PLAN.md). The cross-library photo catalog schema and CLI skeleton are in progress (see [Photo catalog](#photo-catalog)).

## Setup

```bash
cd ~/Projects/domestic-soul-sniper
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
photo setup
```

Requires `rawtherapee-cli`, `exiftool`, and (recommended) ImageMagick `magick` on PATH.

Config is stored at `~/.config/domestic-soul-sniper/config.yaml` (creator, copyright, archive root, catalog path, tool paths).

## CLI reference

```text
photo setup
photo import <path> [--name SLUG] [--date YYYY-MM-DD] [--limit N] [--color-stock pro-neg-hi|astia|velvia|none]
photo proof  <session>
photo grade  <session> [--stock acros] [--color-stock pro-neg-hi|astia|velvia|none]
photo meta   <session> [--keyword K]... [--gps LAT,LON | --strip-gps]
photo export <session>
photo status <session> [--json]
photo catalog init   [--db PATH]
photo catalog status [--db PATH] [--json]
photo catalog stats  [--db PATH] [--source SHARE] [--year YYYY] [--json]
photo catalog scan   <local-parent-dir> [--source-id NAME] [--db PATH] [--json]
photo catalog scan-remote <nas-root> [--source-id NAME] [--chunk PATH]... [--host HOST] [--db PATH] [--json]
photo catalog report [--source SHARE] [--chunk PATH] [--db PATH] [--json]
photo catalog report --out report.md [--source SHARE] [--history PATH] [--append-history --history-date YYYY-MM-DD] [--db PATH] [--json]
photo catalog months      [--db PATH] [--source SHARE] [--sort bytes|count|files] [--json] [--csv]
photo catalog files       [--db PATH] [--source SHARE] [--month YYYY-MM] [--capture-month YYYY-MM] [--sort size|date] [--limit N] [--json]
photo catalog months-by-date [--db PATH] [--source SHARE] [--json]
photo catalog on-this-day [MM-DD] [--day MM-DD] [--db PATH] [--source SHARE] [--json]
photo catalog strip       [--db PATH] [--source SHARE] [--month YYYY-MM] [--day YYYY-MM-DD] [--json]
photo catalog correct     [--db PATH] --offset SECONDS (--month YYYY-MM | --path PREFIX... | --session DIR) [--source SHARE] [--json]
photo catalog correct     [--db PATH] --frame PATH --corrected-dt ISO [--confidence 0..1] [--session DIR] [--json]
photo catalog sharpness   [--db PATH] [--source SHARE] [--month YYYY-MM] [--month-day MM-DD] [--filename TEXT] [--format CLASS] [--state STATE] [--limit N] [--rescore] [--json]
photo catalog snapshot    [--db PATH] [--push | --pull] [--out PATH] [--snapshot ID] [--root PATH] [--host HOST] [--remote-root PATH] [--json]
photo catalog restore <snapshot> [--db PATH] [--snapshots-dir PATH] [--force] [--json]
photo catalog shards push    [--db PATH] [--source SHARE] [--chunk PATH]... [--run ID] [--root PATH] [--host HOST] [--remote-root PATH] [--json]
photo catalog shards pull    [--db PATH] [--root PATH] [--host HOST] [--remote-root PATH] [--cache PATH] [--rebuild] [--force] [--json]
photo catalog shards rebuild [--db PATH] [--root PATH] [--host HOST] [--remote-root PATH] [--cache PATH] [--force] [--json]
photo catalog shards status  [--root PATH] [--host HOST] [--remote-root PATH] [--verify] [--json]
photo hygiene <session> [--json] [--cooling-off-days N | --clear-cooling-off-days]
photo purge   <session> [--dry-run] [--confirm PURGE] [--expected-images N] [--expected-files N] [--json]
photo watch-cards <mount> [--port N] [--state-dir DIR] [--no-open] [--json]
photo watch-cards --watch [--root DIR]... [--port N] [--poll-seconds S] [--no-open] [--json]
```

`<session>` is the session directory path (the folder that contains `session.yaml`).

## Usage

### Web cull, grade, and export

Run `photo web` and use the shoot list in the collapsible sidebar to choose a session. The top navigation separates **proofs**, **grading**, and **export**. Proofs contains culling plus location, keyword, and time metadata. Grading shows picked and undecided frames together; rejected frames stay out. Select frames with their `[ ]` toggles or Shift-click a range. With a selection, tune previews and full-quality grading apply only to those frames; with no selection, they apply to every non-rejected frame. Tune previews are fast RawTherapee renders. Export controls write print and web outputs for picked, non-rejected frames. Dual-variant sessions get a **variant** switch (mono / color) next to the frame counts so the graded, print, and web views can show either version; the switch stays hidden on legacy single-stock sessions.

### Dual-variant grade and export (mono + color)

Every kept frame can ship as two pictures: the monochrome **Acros** look and one **color** look. The session field `color_stock` turns this on; new sessions take it from config `color_stock` (default `pro-neg-hi`), and `photo grade --color-stock velvia|astia|pro-neg-hi` changes it for a session. `--color-stock none` turns it off.

- Modes: monochrome = base recipe + `--stock` (default `acros`) + the session `tune.pp3` overlay. Color = base recipe + `color_stock` only. **The tune overlay is mono-only**: `tune.yaml` was tuned against the Acros proofs, so letting it touch the color render would skew the color look. Same rule in previews.
- Outputs: `graded/mono/<stem>.jpg`, `graded/color/<stem>.jpg` and `export/print/{mono,color}/<stem>_print.jpg`, `export/web/{mono,color}/<stem>_web.jpg`. The `_print` / `_web` suffixes stay, so stem matching in purge, meta, and export works unchanged.
- Meta: identity, keywords, and GPS run on both variants; `strip_sensitive` and the identity re-stamp in export cover all four output sets. Rejecting a frame removes both variants everywhere.
- Status: `photo status --json` adds `color_stock`, `variants`, `graded_mono`, `graded_color`, `export_print_mono`, `export_print_color`, `export_web_mono`, `export_web_color`. The legacy `graded` / `export_print` / `export_web` keys keep their meaning: the number of frames with an output.
- Folder names live in one function (`Session.variant_rel_dir`), so the Plex layout decision (GSD-304) changes that function only.

**Legacy sessions are untouched.** A session whose `session.yaml` has no `color_stock` keeps the flat `graded/`, `export/print/`, `export/web/` folders and the single-stock behavior. Nothing needs a re-grade.


### Typical shoot (CLI)

```bash
source ~/Projects/domestic-soul-sniper/.venv/bin/activate

# 1. Import from card or folder (never modifies the source)
photo import /run/media/$USER/CARD --name downtown-walk
# or from an existing folder, with a smoke limit while testing:
photo import ~/Pictures/rawr --name downtown-walk --limit 5

# Capture the session path from import output, or set it explicitly:
SESS=~/Pictures/archive/2025/2025-11-28-downtown-walk

# 2. Neutral proofs for culling
photo proof "$SESS"
# open $SESS/proof/neutral/ in a viewer

# 3. Optional cull: drop keeper stems (or empty marker files) into selects/
#    empty selects/ = process all raws
touch "$SESS/selects/DSCF5807"
touch "$SESS/selects/DSCF5808"

# 4. Grade (default stock: acros; new sessions also grade the color variant)
photo grade "$SESS"
# photo grade "$SESS" --stock acros --color-stock pro-neg-hi
# photo grade "$SESS" --color-stock velvia   # or astia | none
# -> $SESS/graded/mono/ and $SESS/graded/color/

# 5. Metadata
photo meta "$SESS" --keyword street --keyword xe3
# photo meta "$SESS" --gps 37.7749,-122.4194
# photo meta "$SESS" --strip-gps

# 6. Export print + web packs (one per variant)
photo export "$SESS"
# mono print:  $SESS/export/print/mono/   web: $SESS/export/web/mono/
# color print: $SESS/export/print/color/  web: $SESS/export/web/color/
# (legacy sessions without color_stock stay flat: export/print/, export/web/)

# 7. Status (human or JSON for agents)
photo status "$SESS"
photo status "$SESS" --json
```

### Photo catalog

The catalog is a SQLite index of the whole photo backlog (default
`~/.local/share/domestic-soul-sniper/catalog.db`, override with
`catalog_path` in config or `--db`). It is a **regenerable cross-library
index**: `session.yaml` remains the source of truth inside a session, and the
catalog can be deleted and rebuilt from the originals at any time.

```bash
photo catalog init
photo catalog status --json
photo catalog stats --json
photo catalog scan /path/to/local/copy/Unprocessed\ Photos --source-id "Family Photos" --json
```

Schema version 3 (`PRAGMA user_version`) has three tables:

- `files` — one row per share-relative path, natural key `(source, relative_path)`.
  Stores size, mtime, extension/container, frame class (`raw`, `jpeg`, `tiff`,
  `png`, `heic`, `image`, `video`, `stub`, `other`), folder year-month and
  folder date, filename date, EXIF date, and corrected date plus source
  (`user-uniform`, `user-frame`, `exif`, `filename`, `folder`) and
  confidence (and a `date_confidence_label` of `high`/`medium`/`low`). Parsed
  dates keep the raw date strings beside them (`filename_dt_raw`,
  `folder_dt_raw`, `exif_dt_raw`). `sha256`/`hashed_at`, `session_ref` and
  `last_scan_run_id` are nullable for later enrichment. Indexed on size,
  folder month, corrected month-day (`substr(corrected_dt, 6, 5)` for On This
  Day) and sha256. v3 rebuilds the table to widen the `corrected_source`
  CHECK; legacy `manual` rows migrate to `user-frame`.
- `scan_runs` — source, root path, started/finished timestamps, status, and
  counts. Synology `@eaDir` resource stubs are counted separately (`stubs`,
  `stub_bytes`) from real images (`images`) and videos (`videos`), so a folder
  like `2004/2004-01` reports 65 images and 67 stubs, not 132 images.
- `scan_chunks` — one row per `(source, chunk_path)` where a chunk is a
  top-level subdirectory of the scanned root (`.` covers files directly in the
  root). Stores status, the scan run that owns it, per-chunk counts and any
  error. A chunk that finished is skipped on the next scan; a failed or
  interrupted chunk is retried and its file rows upserted, so a scan resumes
  without duplicate rows.

`photo catalog scan` is metadata-only and resumable: it walks the folder,
writes path, size, mtime and extension per file (no content reads, no EXIF),
and excludes `@eaDir`, `#recycle`, `.DS_Store`, `Thumbs.db` and
`*.@synoresource` / `*.@synoeastream` derivative files. Filename timestamps
(`2003-03-07T15-48-09-...`) become `filename_dt` and win over the folder
year/month `folder_dt`; epoch-looking dates (1969/0001) get low confidence.
Each chunk commits in its own transaction, so a killed scan resumes at the
next unfinished chunk. Output lists counts per chunk plus a total (human or
`--json`).

EXIF enrichment and dedup are future issues.

### Remote inventory over SSH (NAS)

`photo catalog scan-remote` is the same resumable importer with an SSH
transport: the repo ships `nas_scan.py`, pipes it to the NAS on stdin
(`ssh <host> python3 - <root> [chunk ...]`) and streams stat-only JSONL back
into `files` / `scan_chunks` / `scan_runs`. Nothing but `stat` is read and
nothing is written on the NAS. Host alias and interpreter come from config
(`nas_host`, default `lewinarchives`; `nas_python`, default `python3`), or
`--host` / `--python`.

```bash
# one top-level folder at a time (rows stay keyed by the share root)
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" --chunk 2003
photo catalog report --source "Unprocessed Photos" --chunk 2003 --json
# narrow pass inside a big year, or root-level files only
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" --chunk 2021/2021-07
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" --chunk .
# second source, CR2 pile
photo catalog scan-remote "/volume1/Photo Archive/tommy"
```

With no `--chunk` the NAS reports its top-level folders in one cheap list
call and every unfinished one is scanned in order; completed chunks are
skipped, so a run paused by sleep, an SSH drop or Ctrl-C resumes where it
stopped with no duplicate rows. `photo catalog report` prints files, GB and
by-format counts for one source or chunk — the payload for the per-folder
Linear scoreboard comment.

### Date triangulation and corrections (GSD-301)

Backlog dates can disagree three ways (filename vs EXIF vs folder). One
resolver in `dates.py` picks the best-available date for every catalog row:
user correction override (`user-uniform` / `user-frame`), then `exif_dt`,
then `filename_dt`, then `folder_dt`, surfacing the source and confidence
(epoch-looking years and implausible future years drop to low confidence).
Month aggregates, On This Day grouping, the neighbor strip, and the web
endpoints all use it.

```bash
# one uniform offset for a folder-month, path range, or session
photo catalog correct --source "Family Photos" --month 1969-07 --offset -31546817
photo catalog correct --session ~/Pictures/archive/2004/2004-01-02-roll --offset -3600
# per-frame override
photo catalog correct --source "Family Photos" \
  --frame "Unprocessed Photos/2004/2004-01/DSCF1234.RAF" \
  --corrected-dt "2004-01-02 07:44:45" --confidence 0.8
# re-bucketed views and neighbor-day strip (prev / selected / next)
photo catalog months-by-date --json
photo catalog on-this-day 01-02 --json
photo catalog strip --month 2004-01 --json
```

Corrections write `corrected_dt`, `corrected_source` and confidence into the
catalog. Session-scoped corrections mirror `dt_offset_seconds` (and
`date_correction_source` / `frame_corrections`) into `session.yaml`, reusing
the existing import/proof/meta offset mechanics. Originals are never touched
and EXIF is never rewritten. `photo web` serves the three-panel neighbor strip
at `/strip` (with month buckets and an On This Day panel), backed by
`/api/strip`, `/api/months` and `/api/on-this-day`.

### Thumbnails, catalog cull marks and the library view (GSD-320)

The date strip (`/strip`) and the On This Day mode of the cull page show real
thumbnails, not text rows. Every frame in those views comes from one endpoint,
`GET /api/thumb?source=<source>&path=<relative_path>[&edge=320|1024]`, which
looks the row up in the catalog by `(source, relative_path)`. A path that is
not a catalog row, or that tries `..`, is a `400` — no filesystem path is ever
accepted.

Thumbnail cache (never inside a photo tree, so the NAS stays read-only):

- Location: `$DOMESTIC_SOUL_SNIPER_THUMB_CACHE`, else
  `$XDG_CACHE_HOME/domestic-soul-sniper/thumbs`, else
  `~/.cache/domestic-soul-sniper/thumbs` (same path on Mac and Linux).
- Name: `sha256("<source>|<relative_path>|<size_bytes>").jpg` for 320 px,
  with `-<edge>.jpg` for larger edges; a `.json` sidecar records the source
  dimensions, method (`resized` or `embedded-preview`), tag, and whether the
  original came over SSH.
- Size: long edge ~320 px (or the requested `edge`, max 1024), JPEG quality
  stepped down (80/70/60/45) until the file is under 200 KB.
- On a miss: read the original if the scan root is on this machine; otherwise
  pull it read-only over SSH from `nas_host` (`cat` via `BatchMode=yes` ssh,
  the jeanine/larry read-only account — never jd's admin login) into the
  cache's work dir, make the thumb, delete the temp copy. RAW files use the
  camera's embedded preview (`PreviewImage`, then `JpgFromRaw`); JPG/PNG/TIFF
  are resized directly with ImageMagick `magick` (macOS falls back to `sips`).
- Missing or unusable preview: a grey SVG tile with the filename and reason is
  served (status 200, `Cache-Control: no-store`); the reason is appended to
  `<cache>/placeholder-log.jsonl`. Never a broken image, never a 500.
- Eviction: placeholders are not cached, real thumbs are persistent and small
  (~20-60 KB each). Delete the cache directory to reclaim space; it rebuilds
  on demand. If it grows too large, delete the oldest files by mtime.

Cull marks live on the catalog row (schema v4): `cull_state` (`keep`,
`reject`, or NULL), `cull_marked_at` (ISO time of the last change), and
`cull_mark_source` (`library`, `onthisday`, or a session name). `POST
/api/cull-mark` with `{source, path, state}` writes one row — `state` is
`keep`, `reject`, or `clear`. Clearing sets `cull_state` NULL but still
stamps `cull_marked_at`, so an older mark from another machine cannot come
back on merge. Rescans, hashing and date fixes never touch these columns.
Marks ride through snapshots (`FILES_COLUMNS`), and on merge the row with the
newer `cull_marked_at` wins, even when the newer row is a clear.

The cull page (`/`) gains two modes next to proofs/grading/export:

- **library** — browse the whole scanned catalog 60 rows at a time from
  `GET /api/library?month=YYYY-MM&month_day=MM-DD&filename=&frame_class=&state=&page=&page_size=`.
  The header line shows the total and the counts by state (`12,345 scanned ·
  unmarked 12,000 · keep 200 · reject 145`); counts ignore the state selector.
  A 12k-file month never renders at once: the next page loads as you reach the
  bottom. Cards carry keep/reject/clear buttons that post `/api/cull-mark`.
- **on this day** — MM-DD picker (default today), same card grid, same
  keep/reject/clear marks, from `/api/on-this-day?month_day=MM-DD`. `/today`
  now redirects to `/?mode=onthisday` (with `month_day` if given), so there is
  one On This Day implementation and one style.

Click any card to open a larger preview (1024 px thumb) with filename, capture
time, source, size and folder. Non-goal: video thumbs are a placeholder tile.

### Machine sharpness hints (GSD-88)

A suggestion, never an auto-reject: a person still marks keep or reject.
`photo catalog sharpness` scores proof images in bites (same filters as the
library plus `--limit`, default 60; rows already scored are skipped unless
`--rescore`). `sharpness.py` tries ImageMagick (`magick`/`convert`) first and
falls back to `ffmpeg` on machines without it (this Mac). The score is the
variance of a 3x3 Laplacian edge filter on a grayscale copy scaled to 512 px
(ImageMagick fx `standard_deviation`, squared to 8-bit pixel units). Higher is
sharper. The session `proof/neutral` JPEG is used when local; otherwise the
same 1024 px preview the library shows is materialised through `thumbs.py`.

Scores live on the catalog row (schema v5): `sharpness`, `sharpness_at`,
`sharpness_backend`; rescans keep them and snapshots carry them (newest
`sharpness_at` wins on merge). The library accepts `sort=date|softest|sharpest`
(unscored rows last) and shows a **looks soft** badge when the score is under
`sharpness_soft_threshold` in config (default 100.0 — a starting guess for JD
to tune, not a verdict). A badge never changes a cull mark.

### Library chrome, calendar/sessionize rail and command palette (GSD-329)

The cull page (`/`) now carries the refined Elyx app chrome:

- **Icon rail + library sidebar** — the left rail switches proofs, grading,
  export, library and On This Day; On This Day is one mode tab, not a separate
  top bar link (GSD-330). The sidebar has a catalog search box and a
  collapsible decade → year → month tree with file counts from
  `GET /api/months`; clicking a month filters the library
  (`/api/library?month=YYYY-MM`). The full-year tree is built in the browser,
  no extra scan. The tree opens on the active month's branch (the month filter,
  else this calendar month, else the newest catalog month) with that month
  highlighted, so it never loads fully collapsed (GSD-330).
- **Open-shoot tabs** — the top bar lists open sessions (active shoot
  highlighted) with a `+` button that opens card import.
- **Calendar + On This Day rail** — the right rail shows a month calendar
  with previous/next/TODAY arrows and a blue dot (5 px) on days that have
  frames. Dots and
  the summary line come from one call: `GET /api/day-counts` returns
  `{"days": {"12-22": {"files": 8, "first": 2003, "last": 2025}}, ...}` used
  as resolved dates (`/api/months` logic), no new scan. Clicking a date opens
  On This Day for that MM-DD; the summary line reads
  `On this day — Dec 22 across all years · 8 frames (2003–2025)`.
- **Sessionize panel** — the rail has a copied/referenced mode switch, split
  before/after selection and remove-marker buttons, editable range names with
  per-range counts and time spans, and `confirm — create sessions`. It calls
  the existing `/api/sessionize` and `/api/job` endpoints. Visible frames
  spanning one source resolve to their common folder (roots come from
  `/api/library`); if frames span multiple sources the panel asks you to pick
  one folder and `/sessionize?path=…` handles that case.
- **Command palette (`⌘K` / `Ctrl-K`)** — searchable overlay with Sessionize,
  Recent and Danger Zone groups. Arrow keys navigate, Enter runs, Esc closes;
  mouse hover/click works too. Actions call the same code as the buttons
  (Sessionize visible frames, Sessionize folder, Hide in-session toggle,
  recent shoot jump, Delete rejected with its usual confirmations). The
  library toolbar has the **hide in-session** checkbox that the palette
  toggles.
- **Fonts** — Oswald remains the edge-print font; JetBrainsMono NF is served
  from `/font/JetBrainsMonoNerdFont-Regular.ttf` for timecode/mono text so the
  design renders match the web views. All screens share the refined color
  tokens (`design/elyx/tokens/colors.elyx`).

### On This Day home view (GSD-302)

`photo web` still serves the On This Day view; since GSD-320 it is a mode of
the cull page at `/?mode=onthisday` and `/today` redirects there. It asks the
catalog what was captured on one calendar day (MM-DD, default today) across
every year, and reads only the catalog, the archive root and the local proxy
cache — so it works from any machine with a checkout and SSH to the NAS.

```bash
photo catalog on-this-day            # today's month-day, human summary
photo catalog on-this-day --day 08-13 --json
photo catalog on-this-day 08-13 --source "Unprocessed Photos" --json
```

Every frame shows:

- **state**: `finished` (an export JPEG exists in its session), `in_session`
  (linked `session_ref` to a session on disk, not exported yet),
  `needs_date_fix` (date came from the folder month or is low confidence),
  or `backlog` (untouched, date trusted). Priority is finished, in session,
  needs date fix, backlog.
- **date label**: plain words for the date source ("camera date",
  "filename date", "folder month (guess)", "user corrected"). A fallback
  date is flagged with `date_fallback`.
- **preview**: `export`, `session_proof` or `local_proxy` when a local image
  is on this machine, else `nas_pull` (needs pulling from the NAS). Local
  proxies live under `proxy_root` (config, default
  `~/.local/share/domestic-soul-sniper/proxies`) as
  `<proxy_root>/<source>/<relative_path with .jpg>`.
- **links**: never a dead end. A finished frame links its export
  (`/preview?source=&path=`), an in-session frame links the cull UI on that
  session (`/?session=<session path>`), and every frame links the neighbor
  strip around its day (`/strip?day=YYYY-MM-DD&frame=<relative_path>`,
  which highlights the frame).

`years` lists every year from the first to the last in the catalog, so empty
years stay visible: `frames`, `no_frames` (month scanned, no captures that
day), `month_not_scanned` or `year_not_in_catalog` (coverage gaps, listed in
`gaps`). `coverage` carries the catalog totals — files, dated %, trusted-date
%, scan chunks completed — a `partial` flag, and per-year months scanned.
Endpoints: `/today`, `/api/on-this-day?month_day=MM-DD`, `/preview`.

### Catalog snapshots and restore (GSD-296)

A snapshot is a small immutable directory that lets any Mac or Linux box resume
from the NAS instead of re-scanning the whole backlog. One snapshot is written
per timestamp under the NAS control folder:

```text
/volume1/Photo Archive/domestic-soul-sniper/catalog/<YYYYMMDDTHHMMSSZ>/
  manifest.json                 # schema version, app version, counts, checksums
  catalog.sqlite.gz             # gzipped SQLite backup (bookkeeping + safety blob)
  files.jsonl.gz                # gzipped JSONL of every files row
  shards/<source>/<folder>.jsonl.gz  # one shard per (source, folder path)
```

`manifest.json` records `schema_version` (currently 4), `app_version`,
`created_at`, `counts` (files, images, videos, stubs, bytes, ...),
`per_extension` totals, month-aggregate digests, the `shards` list with row
counts, and the sha256 of every blob. Snapshots are immutable: pushing never
overwrites an existing snapshot directory.

**Merge protocol (`shard-merge-v1`).** The catalog database is always derived
from per-folder shards keyed by `(source, chunk_path)` — one small JSONL file
per source + folder — not from hand-merging two SQLite files. When shards from
different machines collide on `(source, relative_path)`, the merge rules are
explicit: scan fields come from the most recently updated scan row; user date
fixes (`user-uniform` / `user-frame`) always win over scan-derived dates (the
most recent user fix wins a collision); enrichment fields (`sha256`,
`hashed_at`, `session_ref`, `last_scan_run_id`) keep the latest non-null
value; cull marks (`cull_state`, `cull_marked_at`, `cull_mark_source`) come
from the row with the newer `cull_marked_at`, even when that row is a clear.
Restoring rebuilds `files` strictly from the shards, then copies the
`scan_runs` / `scan_chunks` bookkeeping from the verified SQLite backup.

```bash
# create a local snapshot (default store: ~/.local/share/domestic-soul-sniper/snapshots)
photo catalog snapshot --db ~/.local/share/domestic-soul-sniper/catalog.db

# push it to the NAS control folder (host from config nas_host, default lewinarchives;
# remote root from config snapshot_remote_root, default /volume1/Photo Archive/domestic-soul-sniper/catalog)
photo catalog snapshot --push --db ~/.local/share/domestic-soul-sniper/catalog.db

# offline / local test without a NAS: a local directory stands in for the control folder
photo catalog snapshot --push --root ./control --db ./catalog.db
photo catalog snapshot --pull --root ./control
photo catalog restore <snapshot-id> --db ./restored.db
```

Restore from scratch on a clean machine (no existing catalog needed):

```bash
photo catalog snapshot --pull            # pulls the latest snapshot into the local store
ls ~/.local/share/domestic-soul-sniper/snapshots/
photo catalog restore <snapshot-id> --db ~/.local/share/domestic-soul-sniper/catalog.db
# or point at a snapshot directory directly:
photo catalog restore ~/.local/share/domestic-soul-sniper/snapshots/<snapshot-id> \
  --db ~/.local/share/domestic-soul-sniper/catalog.db
```

`restore` verifies every blob checksum, row count, per-extension total, and
both month-aggregate digests against the manifest before replacing the target
path. It refuses to overwrite an existing non-empty catalog unless `--force`
is passed. It also refuses a snapshot whose `schema_version` differs from the
running code — an older snapshot on newer code fails loudly with a
non-zero exit and no database written — instead of loading it quietly.

The control folder `/volume1/Photo Archive/domestic-soul-sniper/` does not
exist on the NAS yet; JD creates it and grants write on that subfolder only.
Until then use `--root <local-dir>` or test against local snapshot paths. The
NAS photo shares stay read-only.

### Canonical shard store: incremental push and pull (GSD-312)

The canonical catalog record is now an **append-only shard store** on the NAS
control folder. SQLite snapshots from GSD-296 remain as convenience copies
alongside shards, never as the canonical record.

```text
/volume1/Photo Archive/domestic-soul-sniper/catalog/shard-store/
  manifest.jsonl                       # append-only: one JSON line per shard, never edited
  shards/<sha256>.jsonl.gz             # immutable gzipped JSONL of the exact scanner rows
```

The default remote root is the control folder from `snapshot_remote_root`
(`/volume1/Photo Archive/domestic-soul-sniper/catalog`); `--root <local-dir>`
points at a local stand-in for offline work and tests. Only this subtree is
ever written — the rest of the NAS stays read-only.

One shard line is keyed by `(source, chunk_path, scan_run_id)` and records:
`format`, `format_version`, `shard_id` (the payload sha256), `source`,
`chunk_path`, `scan_run_id`, `schema_version`, `app_version`,
`merge_protocol`, `rows`, `bytes`, `sha256`, `path`, `created_at`, and
`supersedes` (the previous shard id for the same source + chunk, or null).
`supersedes` is how a re-scan of one chunk replaces the older shard without
editing or deleting the old line.

```bash
# publish only the chunks this machine just scanned (repeatable --chunk;
# omit --chunk to publish every completed chunk for --source / all sources)
photo catalog shards push --db ./catalog.db --source "Unprocessed Photos" --chunk 2021/2021-07
photo catalog shards push --db ./catalog.db --source "Unprocessed Photos" --root ./control

# verify the manifest and every active shard payload
photo catalog shards status --root ./control --verify

# fetch only shards this machine lacks, merge them into the existing catalog
photo catalog shards pull --db ./catalog.db --root ./control

# delete-and-rebuild the local catalog purely from the shards
photo catalog shards rebuild --db ./catalog.db --root ./control --force
```

**Push safety.** Push verifies the payload against its manifest line before
storing anything: a bad sha256, row count, byte total, source, or chunk is
refused with a clear error. Pushing an identical shard again (same sha256) is
a quiet no-op, not an error. A conflicting payload for the same
`(source, chunk_path, scan_run_id)` is refused.

**Pull and merge.** Pull fetches only shards missing from the local cache
(`<db>.shard-cache/`), verifies each payload, computes canonical manifest
totals (unique merged rows, chunks, bytes), and merges only shards this
database has not applied yet (tracked in `<db>.shards.json`). Incoming rows
are upserted; rows outside the pulled chunks are left untouched. Per-chunk
row counts are checked against the manifest line. `shards pull --rebuild
--force` (or `shards rebuild --force`) rebuilds from shards alone and must
produce identical aggregates.

**Merge rules (`shard-merge-v1`).** The natural key is
`(source, relative_path)`. For rows seen more than once:

* the newer scan run wins for mutable scan-derived fields: `folder`,
  `filename`, `extension`, `container`, `frame_class`, `is_stub`,
  `size_bytes`, `mtime`, `folder_year`, `folder_month`, `folder_year_month`,
  `folder_dt`, `folder_dt_raw`, `filename_dt`, `filename_dt_raw`, `exif_dt`,
  `exif_dt_raw`, non-user `corrected_dt` / `corrected_source` / `confidence`
  / `date_confidence_label`, `last_scan_run_id`, and `updated_at`;
* user date fixes (`corrected_source` is `user-uniform` or `user-frame`)
  always win over scan-derived dates; the most recent user fix wins a tie;
* enrichment fields (`sha256`, `hashed_at`, `session_ref`,
  `last_scan_run_id`) keep the latest non-null value.

**Schema mismatch is loud.** A manifest line or shard written by a different
catalog schema version (for example v2 against v3 code) is refused with a
non-zero exit and no database write — it is never migrated silently.

**Two phases.** Phase 1 (bulk load) has exactly **one writer**: the Mac/Larry
team publishes shards per top-level folder while the GSD-298 inventory runs;
other machines stay read-only replicas and only call `shards pull`. Phase 2
(parallel incremental scanning) starts once bulk load completes: several
machines scan different chunks at the same time, publish only their own chunk
shards, and disjoint chunks merge cleanly. A re-scan of the same chunk on
another machine appends a `supersedes` line and resolves by the merge rules
above. Manifest appends use a lock so parallel pushes do not interleave lines.

**Jeanine's skill.** Once shards exist, `skills/jeanine-catalog` must call
these commands (`photo catalog shards pull` to catch up a read-only replica,
`photo catalog shards push` only if she is ever given the single-writer role)
and must not invent its own sync or copy database files between machines.

### Session sync with the NAS (GSD-303)

`photo sync <session>` moves one photo session between this machine and the
NAS control folder over rsync + SSH — no SMB mount. Sessions land under the one
allowed write spot:

```text
/volume1/Photo Archive/domestic-soul-sniper/sessions/<year>/<session>/
```

```bash
# push finished work (export/ JPEGs) + decision files (session.yaml, tune.yaml,
# tune.pp3, selects/**, rejects/**) every run — default mode
photo sync ~/Pictures/archive/2023/2003-03-15-pilot --push

# same, but also send and pull bulk raw/ files
photo sync <session> --push --raws
photo sync <session> --pull --raws

# pull decision files + only the RAWs listed in selects/ (for a final grade)
photo sync <session> --pull

# show what would move, change nothing
photo sync <session> --push --dry-run

# offline test without a NAS: a local folder stands in for the sessions root
photo sync <session> --push --root ./sessions
# on a machine that never saw the session: pull into a bare folder named
# YYYY-MM-DD-slug and session.yaml is built from the pulled copy
photo sync ./archive/2023/2003-03-15-pilot --pull
```

How a run stays safe:

- **Manifest in `session.yaml`.** A `sync` block records host, remote path,
  last run, and `{relative path: {size, sha256, local_mtime, remote_mtime}}`
  for every file both sides have agreed on. `session.yaml` itself is compared
  without its `sync` block, so writing the manifest never looks like a content
  change. On pull, `session.yaml` is merged field-wise so the local `path` and
  manifest survive.
- **Three-way compare.** Identical files skip. A file changed on one side only
  flows that way. A file changed on *both* sides since the last sync stops the
  run with a conflict list, and nothing is written that run — no silent
  resolution.
- **Deletes never propagate.** A missing file on the other side is copied; a
  missing file here is skipped; nothing is ever removed.
- **Verified transfers.** Every moved file is re-hashed at the destination and
  compared with its source; a mismatch fails the run (exit 1). Runs are
  appended to `<session>/logs/sync.log`, and `photo status --json` grows a
  `sync` block (`configured`, `host`, `remote_path`, `last_sync`,
  `last_direction`, `tracked_files`, `last_result`).
- **Bulk stays put by default.** Exports and derived `graded/` / `proof/`
  intermediates are not pulled; `logs/` and hidden files never travel.
- Config keys: `sync_remote_root` (default
  `/volume1/Photo Archive/domestic-soul-sniper/sessions`) and `nas_host`
  (default `lewinarchives`). The NAS-side helper is `nas_sync.py`, shipped in
  the repo and piped over SSH, the same shape as `nas_scan.py`.

### Exact-duplicate detection (GSD-295)

Three read-only steps over the catalog. Nothing is moved, renamed, tagged or
deleted, and the photo folders stay read-only.

```bash
# 1. candidates: catalog rows grouped by identical size (unique sizes skipped).
#    Rows inside a group are sorted by twin filename (ignores -1, -2, -theta).
photo catalog dupes candidates --source "Unprocessed Photos" --json

# 2. hash: stream-hash candidate files, one NAS folder at a time, storing
#    sha256 + hashed_at in the catalog.  Resumable: rows that already have a
#    fingerprint are skipped, and a live size mismatch is skipped, not hashed.
photo catalog dupes hash --source "Unprocessed Photos" --month 2016-12 --json
# offline test without a NAS: a local folder stands in for the share root
photo catalog dupes hash --root ./nas-share --json

# 3. report: exact-duplicate groups (same sha256), copies per group,
#    reclaimable bytes = size x (copies - 1), rolled up per folder-month
#    keyed by (source, folder, month label) — a bare month label such as
#    2014-03 can exist in several folders.
photo catalog dupes report --source "Unprocessed Photos" --json
# also write dupes-report.json / .md to the NAS control folder dupes/
photo catalog dupes report --push
```

`photo catalog dupes hash` reuses `nas_sync.py --hash` (GSD-303) over SSH, so
there is no new remote script. The share root comes from the `root_path` the
last scan of that source recorded (`--remote-root` overrides it), and the hash
pass runs one folder per round trip so the NAS stays calm. `--limit N` caps a
run for smoke tests; a rerun picks up the rest.

**Canonical keeper rule (for approval before any deletion issue runs).** Every
exact-duplicate group names one copy as the keeper. First rule that decides
wins:

1. a path a session already references (`session_ref` is set) — work in
   progress keeps its source;
2. earliest year folder (2016 before 2020 before 2021; undated last);
3. shortest path;
4. alphabetical path.

The rule is written into every report (`keeper_rule`) and shown beside each
group (`role: keeper` / `copy`). Reclaimable bytes are attributed to the
folder-month of each non-keeper copy. While candidates are still unhashed the
report also carries `totals.potential_reclaim_*` as a ceiling; only
`totals.reclaimable_*` is confirmed by sha256.

### Dedupe reclaim: delete lists and a gated delete (GSD-345)

A delete list (manifest) is built per folder-month from the report. Nothing is
deleted until a person approves that exact list.

```bash
# 1. build the list for one folder-month: extra copies only, keeper kept.
#    Copy count and byte total must match the report row byte for byte.
photo reclaim manifest --source "Unprocessed Photos" \
  --folder 2014/2014-03 --month 2014-03 --json

# 2. dry run: copy count, exact bytes, catalog agreement. Deletes nothing.
photo reclaim dry-run --manifest <manifest.json> --db <catalog.db> --json

# 3. owner review gate: a person's name, bound to the list hash
photo reclaim approve --manifest <manifest.json> --approver JD

# 4. gated delete: approved list + confirm word + the reviewed totals
photo reclaim delete --manifest <manifest.json> --confirm DELETE \
  --expected-files 10084 --expected-bytes 74940000000
```

Gates on every delete: owner approval bound to the manifest's `list_sha256`
(a rebuilt list stops matching), the confirm word `DELETE`, the reviewed
totals, an optional `--min-age-hours` wait after approval, and a catalog
re-check that every listed path is still a non-keeper copy. Every group's
keeper is recomputed from the catalog right before the run. The delete runs
on the NAS over SSH (`--host` for a different account alias); `--root` points
at a local stand-in folder for offline rehearsal and tests only. Catalog rows
and shard updates follow the delete in the reclaim pass's own step. See
`docs/gsd-345-reclaim-manifests.md`.

### Scoreboard snapshot report (GSD-297)

`photo catalog report --out report.md` writes one Markdown snapshot of the whole
library, for the Linear document of the same name:

- totals: files, GB, and a by-format table (top 20 formats by size, the rest summed);
- an append-only snapshot-history table: date, inventoried %, hashed candidates,
  duplicate GB, GB freed;
- the top 20 folder-months by size and by image count, each with
  duplicate-reclaimable GB;
- a progress checklist: inventoried, hashed, sessionized, culled, exported,
  purged.

It reads only the local catalog file. No network, no Linear credentials and no
clock reads in the render path, so the same catalog plus the same history file
always gives the same bytes. Duplicate-reclaimable GB is matched to a row by
`(source, folder, folder-month)`, not by the month label alone — 104 month
labels exist in more than one folder. With `--source`, the totals, folder-month
tables, duplicate figures, scan-chunk progress and the hashed / sessionized
counts are all narrowed to that source.

```bash
# regenerate the committed snapshot from the pilot catalog
photo catalog report --out report.md

# scope one source only
photo catalog report --source "Unprocessed Photos" --out report.md

# record a history row and rewrite the report in one step
photo catalog report --out report.md --append-history --history-date 2026-12-18
```

The history lives in `docs/scoreboard-history.jsonl`: one JSON object per line,
oldest first. Rows are append-only — a date earlier than the last row is refused.
`--history PATH` points at a different file.

What the catalog cannot prove yet: culled, exported and purged have no catalog
source, so the checklist says "not tracked in the catalog yet". Duplicate figures
count confirmed sha256 matches only and read "GB so far" while the hashing pass
is unfinished. Nothing in the report moves, renames, tags or deletes an original.

#### Publishing to Linear (3 steps)

The Linear document is **Library master list — NAS inventory and cleanup** in the
domestic-soul-sniper project:
https://linear.app/lewin/document/library-master-list-nas-inventory-and-cleanup-9d32e6ec6eba

The CLI never talks to Linear. A human or agent publishes:

1. Regenerate the snapshot: `photo catalog report --out report.md`.
2. Paste the tables from `report.md` into the Linear document, replacing the
   previous body and keeping the same heading order.
3. Append the history row for this snapshot:
   `photo catalog report --out report.md --append-history --history-date YYYY-MM-DD`
   (use today's date). The row lands in `docs/scoreboard-history.jsonl` and
   `report.md` is rewritten with it — paste the updated history table into the
   document too.

Commit `report.md` and `docs/scoreboard-history.jsonl` together.

### Import-time RAW backup to the NAS (GSD-311)

**Two-copy invariant: two copies in two places.** The moment a card import
finishes, the session's RAWs exist twice: the local session `raw/` folder and
the canonical NAS tree, mirroring the local layout:

```text
<nas_archive_root>/YYYY/YYYY-MM-DD-slug/raw/<same file names as raw/>
# default nas_archive_root == sync_remote_root ==
# /volume1/Photo Archive/domestic-soul-sniper/sessions
```

Both import paths do this: `photo import` and sessionizer **copied** sessions.
Sessionizer **referenced** sessions (backlog, frames stay in place) copy
nothing, so they are skipped.

```bash
# normal import already backs up; the output ends with one of:
#   raw backup: verified -> .../<year>/<session>/raw (N files)
#   raw backup: PENDING (...) — run 'photo sync push' to finish
#   raw backup: FAILED (...) — local raws left in place
photo import /Volumes/CARD/DCIM --name saturday-walk --yes

# status --json exposes raw_backed_up + raw_locations (+ raw_backup status)
photo status ~/Pictures/archive/2026/2026-12-18-saturday-walk --json

# remove the local raw/ copies once the NAS copy is verified (opt-in, logged)
photo evict ~/Pictures/archive/2026/2026-12-18-saturday-walk --dry-run
photo evict ~/Pictures/archive/2026/2026-12-18-saturday-walk

# offline rehearsal: a local folder stands in for the NAS tree
photo evict <session> --root ./nas-sessions
```

How it stays safe:

- **Reuses GSD-303.** The push is one rsync per RAW over SSH with `--partial`
  (resumes per file) and skips files already verified, so a second run moves
  nothing. `--dry-run` capable. Only the new canonical session tree is written
  on the NAS — never the card and never a pre-existing NAS folder.
- **Verified before anything is called backed up.** Every NAS copy is hashed
  and compared with the sha256 already stored in `session.yaml` (the checksum
  authority). Any missing or different file fails the backup loudly: the
  session is marked `failed`, the error goes to `logs/raw-backup.log`, and the
  local copies stay exactly where they are.
- **Provenance in `session.yaml`.** `raw_backup` records local + NAS locations
  (`nas_relative` is `YYYY/YYYY-MM-DD-slug/raw`), `backed_up_at`, `verified`,
  host/root, and any eviction. Frame resolution accepts the NAS location once
  the local copy is gone (`Session.frame_locations()`).
- **Eviction gate.** `photo evict` (and `evict_local_raws`) only removes local
  `raw/` copies after a verified backup, and re-hashes the NAS copy right
  before removing anything. It refuses when the NAS is unreachable or a NAS
  copy is missing or different. Each removal is written to
  `logs/eviction.log`; the NAS copy is never touched.
- **Offline at import.** A sleeping NAS does not hang or fail the import (the
  reachability probe gives up in seconds). The backup is recorded `pending` and
  visible in `photo status --json` (`raw_backed_up: false`,
  `raw_backup.pending: true`); a later `photo sync push` finishes it with the
  same push and verification. It is never silently dropped.
- Config keys: `nas_archive_root` (empty -> `sync_remote_root`),
  `nas_archive_local_root` (local stand-in for tests/offline),
  `raw_backup_enabled` (default `true`).

### Lifecycle purge: cooling-off and split local/NAS deletion (GSD-306)

Two separate jobs, never mixed:

1. **Evict local cache** (`photo evict`) removes the local `raw/` copies after a
   verified NAS backup. Safe anytime, logged in `logs/eviction.log`, NAS master
   untouched.
2. **Purge rejected masters** (`photo purge`) deletes rejected frames (RAW,
   proof, graded, print, web — both variants on a dual-variant session) after
   the cooling-off period. Explicit, confirmed, dry run first, and every
   deleted file lands in a manifest.

```bash
# per-shoot hygiene: undecided, purge-eligible, kept-RAW counts and bytes
photo hygiene <session> --json
photo status <session> --json          # same block under "hygiene"

# per-shoot cooling-off override (config default: cooling_off_days, 30 days)
photo hygiene <session> --cooling-off-days 14
photo hygiene <session> --clear-cooling-off-days

# review first: lists every file, sha256, bytes, and what still waits
photo purge <session> --dry-run
photo purge <session> --dry-run --json

# real run: needs the confirmation word and the reviewed image + file counts
photo purge <session> --confirm PURGE --expected-images 1 --expected-files 5
```

Gates (all must hold before a reject is purge-eligible):

- **Cooling-off elapsed.** The reject time is the reject marker's file mtime
  (markers carry no timestamp). A missing or zero time blocks that frame. The
  latest matching marker wins, so re-rejecting restarts the clock. Config:
  `cooling_off_days` (default 30 — a human-confirmed number); override per
  shoot with the session field `cooling_off_days`.
- **Keepers exported.** Every kept frame (in `selects/`) needs its print and
  web exports in every variant folder. Missing exports block the whole shoot.
- **Never referenced sessions.** Backlog/referenced sessions point at the
  originals in place and are refused outright.

What a real run writes:

- `logs/purge-manifest-<epoch>.json`: session, timestamp, confirmation word,
  cooling-off setting, and one entry per deleted file (`path`, `relative`,
  `kind`, `stem`, `bytes`, `sha256`), plus `bytes_freed`, `images`, `files`,
  `errors`, and the `nas` block.
- `logs/purge.log`: one summary line per run (`nas_deleted=0`).
- `session.yaml`: checksums, counts, and stages refreshed; reject markers stay
  as the decision record.

The web UI's **delete rejected** button uses the same gates: the preview
shows only purge-eligible files (the rest wait out the cooling-off), and a
confirmed delete calls `purge_rejected_masters` and writes the same
manifest. `photo hygiene` exits zero on a hand-edited `session.yaml` with
junk `cooling_off_days` — junk is ignored and config is used.

The NAS master is never deleted by `photo purge`. The manifest's
`nas.targets` lists the NAS paths a deliberate deletion sync must remove, and
`nas.performed` is always `false`. No real NAS delete runs until a human
confirms the first run.

Kept RAWs are placed outside the Plex photo folders (GSD-304):
`<kept_raw_root>/YYYY/YYYY-MM-DD-slug/` — config `kept_raw_root`, default
`/volume1/Photo Archive/domestic-soul-sniper/kept-raws` (the epic control
folder). The hygiene block reports this as `kept_raw_placement`.

### Sessionizer: split a folder into named sessions (GSD-300)

Open `photo web` and click **sessionize** (or go to `/sessionize`). Enter a
parent folder that holds RAFs (a card copy or a backlog folder). The page
lists every RAF in capture order with a thumbnail, and proposes split markers
wherever two photos are more than 90 minutes apart (it was 4 hours until
GSD-299; changed on purpose so the page and the backend share one rule).

- Click a photo, then Shift-click another to select a range.
- Click a gap to add a split marker. Click the orange marker to remove it, or
  drag it to another gap.
- Each range shows its photo count and first-to-last date, and has a name box.
  Proposed names are `alpha`, `bravo`, `charlie`, …
- **confirm — create sessions** makes every range a session in one background
  job, with progress in the header.

Two modes, one flag in `session.yaml`:

| `source_mode` | Mode in the UI | What happens |
|---------------|----------------|--------------|
| `copied` (default) | copied — new shoot | Each range goes through the normal import path: copy, rename, sha256 verify. |
| `referenced` | referenced — backlog | The session keeps the files where they are. Nothing is copied. The originals are read-only and are never moved, renamed, or deleted. |

A referenced session writes `source_paths` in `session.yaml`: a map from frame
stem to the absolute path of the original file. Its `raw/` folder stays empty,
and `photo proof` / `photo grade` read the originals in place (read-only).
`photo purge` refuses to delete files for a referenced session.

HTTP endpoints behind the page: `GET /api/sessionize?path=…` (frames, capture
order, proposed markers, ranked gaps), `GET /api/sessionize/thumb?path=…&rel=…`
(cached embedded preview), `POST /api/sessionize` with
`{path, mode, ranges:[{start, end, name}]}` (0-based, inclusive frame numbers;
starts a job polled at `/api/job?path=sessionize:<path>`).

Full field notes: `docs/gsd-300-sessionizer.md`.

### Ordered frames and gap proposals (GSD-299)

The shared backend for both SD-card import and the NAS backlog. Read-only on
the folder: it orders RAF, CR2, NEF and JPG frames by capture time, extracts
one embedded preview per frame into a cache folder (with its pixel size), and
ranks the time gaps between neighbouring frames.

```text
photo sessionize-frames /path/to/folder --gap-minutes 90 --json
```

- Each frame: `source_path`, `relative_path`, `dt`, `dt_source`
  (`exif` / `filename` / `copy`), `size_bytes`, `format`, `frame_class`
  (`raw` / `jpg`), `camera`, and `preview` (`path`, `width`, `height`,
  `method`) or `null` with a warning when the file has no preview.
- Gaps: every neighbouring pair, largest first. The gaps above the threshold
  (default **90 minutes**, set by `sessionize_gap_minutes` in config or
  `--gap-minutes`) come back as `proposals` with a `split_index`. Nothing is
  split without a human confirming; `auto_split` is always `false`.
- `GET /api/sessionize/frames?path=…&gap_minutes=90` returns the same JSON.
- Previews go to `~/.local/share/domestic-soul-sniper/sessionize-previews/`
  (override with `--work-dir`); a work dir inside the source folder is refused.

Full field notes: `docs/gsd-299-sessionizer-backend.md`.

### Card auto-launch watcher (GSD-310)

Insert a card and the sessionizer opens already filled with that card's
ordered frames and gap proposals. The human confirms the ranges and names on
the page; nothing is copied or imported until then. The watcher only READS
the card.

```text
photo watch-cards /Volumes/CARD          # handle one mount event
photo watch-cards --watch                # poll /Volumes for new cards
photo watch-cards --watch --root /run/media/$USER
photo watch-cards /Volumes/CARD --no-open --json
```

- Checks for still-image files (RAF/CR2/NEF/JPG). A phone, empty drive, or
  other non-card volume is a quiet no-op. Folders present when `--watch`
  starts are baselined; a newly mounted volume that is briefly empty is
  retried for a few polls.
- Dedupe key is volume UUID + mount path, stored in
  `~/.local/share/domestic-soul-sniper/cards/watched.json` (never on the
  card). Repeat mount events while the card stays mounted do nothing; after
  it unmounts and is inserted again, it launches again.
- Starts `photo web --port 8000` if nothing is answering on that port, then
  opens `http://127.0.0.1:<port>/sessionize?path=<mount>`. If no browser can
  open, it prints one line with the exact command and URL. `--no-open` is for
  headless use.
- `GET /api/sessionize` (GSD-300) provides the page's precomputed proposals;
  the watcher and web server never write to the card.

macOS install / uninstall (user LaunchAgent polling `/Volumes`):

```bash
./deploy/watch-cards/macos/install.sh      # PHOTO_PORT=8000 by default
./deploy/watch-cards/macos/uninstall.sh
```

The plist template and scripts live in `deploy/watch-cards/macos/`. Logs go
to `~/.local/share/domestic-soul-sniper/cards/watch.log` and `watch.err.log`.

Linux install / uninstall (udev rule + root script that calls the same
`photo watch-cards` command as the desktop user):

```bash
sudo ./deploy/watch-cards/linux/install.sh /path/to/photo
sudo ./deploy/watch-cards/linux/uninstall.sh
```

The Linux files live in `deploy/watch-cards/linux/`. If udev is not wanted,
`photo watch-cards --watch --root /run/media/$USER` does the same polling
loop as macOS.

Try it on a Mac with a disk image (never touches a real card):

```bash
hdiutil create -size 16m -fs HFS+ -volname TRYCARD /tmp/trycard.dmg
hdiutil attach -nobrowse -mountpoint /Volumes/TRYCARD /tmp/trycard.dmg
mkdir -p /Volumes/TRYCARD/DCIM/100FUJI
# put two test RAFs there with times over 90 minutes apart
photo watch-cards /Volumes/TRYCARD --no-open --json
hdiutil detach /Volumes/TRYCARD
```

Full notes and proof: `docs/gsd-310-card-auto-launch.md`.

### Plex layout spike (GSD-304)

A throwaway experiment for choosing where finished JPEGs and kept RAWs live.
Everything it creates is under the NAS test root
`/volume1/Media/Scratch/gsd-304-plex-test/` (Plex-readable; the old
`/volume1/Photo Archive/domestic-soul-sniper/plex-test/` path is also
allowed) and is deleted again:

```bash
# build the two test trees (A = JPEGs only, B = JPEGs + RAWs alongside)
photo plex-spike setup --manifest docs/gsd-304-plex-setup.json
# create the two test Plex photo libraries, scan, save evidence
photo plex-spike observe --out docs/gsd-304-plex-evidence.json
# delete both libraries and the test tree, list every removed item
photo plex-spike cleanup --report docs/gsd-304-plex-cleanup.json
```

`PLEX_TOKEN` comes from the environment (never a URL or file); host defaults
to `nas_host` (`lewinarchives`) and Plex to
`http://lewinarchives.local:32400` (override with `--plex-url` / `PLEX_URL`).
The script cleans the path, refuses any `--root` outside the two allowed test
roots or containing `..`, reads the sample RAFs read-only, and extracts
preview JPEGs with `exiftool`. On Synology it adds read-only Plex ACLs inside
the test tree only.

Current status, layout evidence, and the recommendation:
`docs/gsd-304-plex-layout.md`.

### Import notes

| Flag | Meaning |
|------|---------|
| `--name SLUG` | Session folder slug (`YYYY-MM-DD-slug`) |
| `--date YYYY-MM-DD` | Override session date (default: first RAF `DateTimeOriginal`) |
| `--limit N` | Import at most N RAFs (dev/smoke) |

RAFs are renamed to:

```text
YYYYMMDD_HHMMSS_X-E3_DSCF####.RAF
```

Re-running import into the same session skips files that already match by sha256.

### Cull with selects

```bash
# process only two frames
rm -f "$SESS/selects/"*
touch "$SESS/selects/DSCF5807"
touch "$SESS/selects/DSCF5812"
photo grade "$SESS"
photo export "$SESS"

# clear selects to process everything again
rm -f "$SESS/selects/"*
```

Select entries can be bare stems (`DSCF5807`), full renamed stems, or dropped proof JPEGs — matching uses the stem.

### Smoke / regression

```bash
photo import ~/Pictures/rawr --name smoke-xe3 --limit 2
SESS=~/Pictures/archive/2025/2025-11-28-smoke-xe3   # use the path import prints
photo proof  "$SESS"
photo grade  "$SESS"
photo meta   "$SESS" --keyword street
photo export "$SESS"
photo status "$SESS" --json
```

### Usage with opencode

Run opencode from the repo (or any cwd) with the venv’s `photo` on PATH, or call the binary by absolute path.

```bash
cd ~/Projects/domestic-soul-sniper
source .venv/bin/activate
opencode
```

Ask the agent in natural language; it should drive the same CLI verbs and use `status --json` as the machine API.

**Example prompts**

```text
Import 3 RAFs from ~/Pictures/rawr as session smoke-xe3, then show status --json.
```

```text
Proof and grade the latest smoke-xe3 session under ~/Pictures/archive. Default stock acros.
```

```text
For session ~/Pictures/archive/2025/2025-11-28-utest-xe3:
- apply meta keywords street, xe3
- export print + web
- report status --json and summarize counts
```

```text
Cull session $SESS to only DSCF5807 and DSCF5808 (use selects/), then re-grade and export.
```

```text
Sitrep on photography pipeline: is lean v1 done? What command runs a 2-frame smoke?
```

**Agent conventions**

1. Prefer real absolute session paths (never leave globs unexpanded).
2. After each stage, run `photo status <session> --json` and read `stages` / `counts`.
3. Do not modify or delete files under the import source tree.
4. Do not commit RAF binaries.
5. Re-runs are safe: import skips identical checksums; grade/export overwrite outputs.

**Minimal agent loop**

```text
photo import <src> --name <slug> [--limit N]
photo status <session> --json          # confirm imported
photo proof <session>
photo grade <session>                  # after optional selects/
photo meta <session> --keyword …
photo export <session>
photo status <session> --json          # all stages true
```

## Session layout

```text
~/Pictures/archive/YYYY/YYYY-MM-DD-slug/
  session.yaml         # includes source_mode (copied|referenced) and, for
                       # referenced sessions, source_paths (stem -> original);
                       # color_stock (dual-variant) when set
  raw/                 # renamed RAF masters (empty for referenced sessions)
  proof/neutral/       # fast cull JPEGs
  selects/             # optional keepers (stems); empty = all
  graded/mono/         # full-res ACROS JPEGs (legacy: graded/)
  graded/color/        # full-res color JPEGs (dual-variant sessions only)
  export/print/{mono,color}/   # full-res delivery JPEGs (legacy: export/print/)
  export/web/{mono,color}/     # long-edge 2048 JPEGs (legacy: export/web/)
  logs/
```

## Recipes

- `recipes/rawtherapee/base-neutral-xe3.pp3` — neutral X-E3 base
- `recipes/rawtherapee/acros.pp3` (+ `acros-ye`, `acros-r`, `acros-g`) — B&W ACROS-like stocks
- `recipes/rawtherapee/velvia.pp3` — color stock, punchy saturated look
- `recipes/rawtherapee/pro-neg-hi.pp3` — color stock, muted portrait look
- `recipes/rawtherapee/astia.pp3` — color stock, soft look
- `recipes/exports/default.yaml` — print + web 2048

## Tests

```bash
source .venv/bin/activate
pytest -q
```

## License

TBD
