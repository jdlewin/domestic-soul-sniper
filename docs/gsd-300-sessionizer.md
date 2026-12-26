# GSD-300 — Sessionizer: name ranges and create multiple sessions

## What it does

One parent folder (a card copy, or a backlog folder) is shown in capture order
in the photo web UI. A human confirms the split markers and names each range,
then creates every session in one pass. Nothing is imported or created until
the confirm button runs.

- **copied** (new-shoot mode): each range goes through the existing
  `import_photos` path — copy + rename to `YYYYMMDD_HHMMSS_X-E3_DSCF####.RAF`
  + sha256 verify. The source tree is read-only.
- **referenced** (backlog mode): each range becomes a session that points at
  the original files in place. Nothing is copied; the originals are never
  moved, renamed, tagged, or deleted.

## Manifest fields (session.yaml)

| Field | Values | Meaning |
|-------|--------|---------|
| `source_mode` | `copied` (default) or `referenced` | How the session's frames relate to the source folder. Older manifests with no `source_mode` load as `copied`. |
| `source_paths` | map `frame stem -> absolute original path` | Only on `referenced` sessions. The frame stem is the original RAF stem (e.g. `DSCF6123`). One entry per frame. |

Example, a referenced session:

```yaml
name: backlog-one
date: '2026-08-13'
path: /Users/x/Pictures/archive/2026/2026-08-13-backlog-one
camera: X-E3
stock: acros
source: /Volumes/nas/Unprocessed Photos/2026-08
source_mode: referenced
source_paths:
  DSCF7001: /Volumes/nas/Unprocessed Photos/2026-08/DSCF7001.RAF
  DSCF7002: /Volumes/nas/Unprocessed Photos/2026-08/DCIM/100FUJI/DSCF7002.RAF
  DSCF7003: /Volumes/nas/Unprocessed Photos/2026-08/DCIM/100FUJI/DSCF7003.RAF
counts:
  raw: 3
  imported_copied: 0
  imported_skipped: 0
  referenced: 3
```

A copied session keeps `source_mode: copied` and an empty `source_paths: {}`.
`raw/` holds the renamed copies as before.

Behavior of a referenced session:

- `raw/` is created but stays empty.
- `Session.list_raws()` returns the originals listed in `source_paths`, sorted
  by filename, so `photo proof` and `photo grade` read the originals in place
  (read-only) and write derived JPEGs into the session folder only.
- `checksums` is empty: the session never hashes the whole NAS folder at
  create time.
- `purge.delete_rejected` refuses a referenced session outright, so no code
  path can delete an original through a session.
- `purge.rejected_manifest` (the delete preview) does not count the referenced
  originals as deletable. It returns `"originals_protected": N` for a
  referenced session so the UI can say the rejected frames stay in place.
- `sync_session` refuses a referenced session in both directions with a
  `SyncError`: its frames live on this machine, so there is nothing to copy
  and the far side would only see an empty session. Both `source_mode` and
  `source_paths` are in `TRAVELLING_SESSION_KEYS`, so a manifest that carries
  them still merges without dropping the fields.

## Capture order and proposals

- Frames for the page come from `sessionize.list_frames`, which since GSD-333
  is the same listing as the shared backend (`build_frame_list` / `photo
  sessionize-frames`): RAF, CR2, NEF and JPG, capture order. The create path
  uses the same list, and copied mode copies any still format (a JPG keeps its
  `.JPG` extension in `raw/`). The page used to be RAF only, which rejected
  every JPG card the backend already handled.
- Copied sessions of JPG frames are listed by `Session.list_raws()` (all still
  formats in `raw/`). Grading and export still assume camera raw files, so a
  JPG session can be created and inspected but not graded yet — that is a
  separate piece of work.
- Capture time: `DateTimeOriginal`, else `CreateDate`, else file mtime, then
  sorted by capture time and relative path.
- Proposed split markers: a new range starts wherever two consecutive frames
  are more than **90 minutes** apart (`DEFAULT_GAP_HOURS = 1.5`, moved from
  the original 4 hours in GSD-299 on purpose so the page and the shared
  backend use one rule; override with `sessionize_gap_minutes` in config or
  `gap_minutes` on the API).
- Duplicate basenames under one parent are refused: the copied-mode import
  matches by basename, so a split by name would be ambiguous. Split by folder
  instead.

## HTTP API (web.py)

- `GET /sessionize` — the Sessionize page.
- `GET /api/sessionize?path=<folder>[&gap_minutes=N]` — `{path, count,
  frames:[{name, stem, relative_path, source_path, dt, dt_source, size_bytes,
  format, frame_class, camera, index}], proposed:[{start, end, name}],
  proposals:[ranked split points], gaps:[all gaps ranked], modes, gap_hours,
  gap_minutes}`. Read-only. The folder must be under an allowed root
  (`~/Pictures`, `/run/media`, `/mnt`, `/tmp`, `/Volumes`).
- `GET /api/sessionize/frames?path=<folder>[&gap_minutes=N]` — the full
  GSD-299 backend payload (all formats, extracted previews with pixel sizes,
  ranked gaps, proposals). See `docs/gsd-299-sessionizer-backend.md`.
- `GET /api/sessionize/thumb?path=<folder>&rel=<relative path>` — cached JPEG
  extracted from the camera's embedded preview with exiftool (cache under
  `~/.local/share/domestic-soul-sniper/sessionize-thumbs`). 404 when the file
  has no preview.
- `POST /api/sessionize` — `{path, mode, ranges:[{start, end, name}]}`.
  `start`/`end` are 0-based inclusive frame numbers from the GET above.
  Returns `{ok, job}` where `job` is `sessionize:<resolved path>`. Poll
  `GET /api/job?path=<job>` for `{state, op:"sessionize", log, progress,
  total, sessions:[{name, path, date, count, source_mode}], error}`.

Validation (all before any write): at least one range, whole-number bounds
inside the folder, ordered and non-overlapping, a name on every range, no two
ranges with the same slug, destination session dir outside the source tree,
and no session already at the destination path.

## Tests

`tests/test_sessionize.py` builds a fixture tree (6 fake RAFs in 2 nested
folders, fake exiftool) and checks:

- capture order and proposed markers on a >4h gap;
- 3 named sessions in copied mode with verified sha256 checksums;
- 1 referenced-in-place session in backlog mode (`raw/` empty, `source_paths`
  on disk, `list_raws()` points at originals, purge refused);
- the source tree hash is byte-identical before and after both modes;
- validation errors and re-run collision refusal;
- the HTTP endpoints end to end, including a job error path.
