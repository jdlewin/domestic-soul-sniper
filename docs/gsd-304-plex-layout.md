# GSD-304: Plex layout test for finished JPEGs and kept RAWs

Status: **done** — evidence captured, layout approved (GSD-304 comment,
2026-12-19), both test libraries and the test tree removed. No production
folder or original was changed.

Second run: 2026-12-18 23:50 EST (2026-12-19 04:50 UTC)
Host: `lewinarchives` (LewinArchives, Synology DSM, aarch64)
Plex: `http://lewinarchives.local:32400` (server 1.41.5.9626)
Test root: `/volume1/Media/Scratch/gsd-304-plex-test`
Source RAFs (read-only): `/volume1/Family Photos/Unprocessed Photos/2020/03/`
and `/volume1/Family Photos/Unprocessed Photos/2021/April/`

## Result: what Plex indexed

| Tree | Contents | Photos indexed | RAW items | Album folders | Duplicate file paths |
|---|---|---|---|---|---|
| A (key 11) | 6 JPEGs only | 6 | 0 | 2 (`2020`, `2021`) | 0 |
| B (key 12) | 6 JPEGs + 6 RAWs alongside | 12 | 6 | 2 (`2020`, `2021`) | 0 |

What the numbers mean:

- **RAW files beside JPEGs show up as extra photo items.** Tree B indexed 12
  photos for 6 shoots: every `.RAF` became its own item next to its
  `_print.jpg` (for example `20200326_133338_X-E3_DSCF4614` and
  `20200326_133338_X-E3_DSCF4614_print`). Each file was indexed once — no
  duplicate file paths — but the library count doubles and the RAW entries
  are non-rendering noise for a viewer.
- **Folder presentation:** Plex grouped by year first (`2020`, `2021`), with
  each year shown as a folder album. The date-slug shoot folders sit under
  the year; they are not top-level albums.
- **EXIF date wins over name and folder.** The `name-clash` sample lives in
  `2020/2020-06-01-name-clash` with a June 1 filename, and Plex showed
  `2020-03-26` (its EXIF date).
- **Forced wrong EXIF date is shown as-is.** The `wrong-exif` JPEG
  (`1999-01-01`) appeared under `1999-01-01`, year `1999`, in tree A. In
  tree B its RAW kept the camera date `2020-03-26`, so the pair split across
  two dates.
- **No EXIF date falls back to scan day.** The `no-date` JPEG appeared as
  `2026-12-19` in tree A and `2026-12-18` in tree B (scan/import date), not
  as the folder date `2020-03-26`.

Approved layout (GSD-304, 2026-12-19): keep kept RAWs in their own tree
outside the Plex photo library folders. RAW files alongside JPEGs double the
photo count with items Plex cannot show; a JPEG-only tree gives a clean
6-photo library for these 6 shoots.

## Test tree built

Both trees were built from six sample RAFs read over SSH (`cat`, never
modified). JPEGs are the embedded camera previews extracted with `exiftool
-b -PreviewImage`; the RAW copies keep their original stems alongside.

| Sample | Variant | Folder | File stem | EXIF date in JPEG |
|---|---|---|---|---|
| DSCF4614 | normal | `2020/2020-03-26-downtown-walk` | `20200326_133338_X-E3_DSCF4614` | 2020-03-26 13:33:38 |
| DSCF4618 | normal | `2020/2020-03-26-downtown-walk` | `20200326_133528_X-E3_DSCF4618` | 2020-03-26 13:35:28 |
| DSCF4025 | normal | `2021/2021-04-10-river` | `20210410_162601_X-E3_DSCF4025` | 2021-04-10 16:26:01 |
| DSCF4619 | wrong-exif | `2020/2020-03-26-downtown-walk` | `20200326_134409_X-E3_DSCF4619` | 1999-01-01 00:00:00 (forced) |
| DSCF4625 | no-date | `2020/2020-03-26-downtown-walk` | `20200326_134928_X-E3_DSCF4625` | none (all time tags stripped) |
| DSCF4626 | name-clash | `2020/2020-06-01-name-clash` | `20200601_090000_X-E3_DSCF4626` | 2020-03-26 13:49:29 (folder/name say June 1) |

Tree `A` held 6 `_print.jpg` files only. Tree `B` held the same 6 `_print.jpg`
files plus 6 matching `.RAF` files beside them. Full bytes/checksums and the
per-file EXIF snapshots are in `docs/gsd-304-plex-setup.json`.

## Commands used

```bash
cd ~/Projects/domestic-soul-sniper
source .venv/bin/activate
export PLEX_TOKEN="$(grep -m1 '^PLEX_TOKEN=' ~/.hermes/.env | cut -d= -f2-)"

# 1. Build the two throwaway trees under the Scratch test root
photo plex-spike setup --manifest docs/gsd-304-plex-setup.json

# 2. Create the two Plex photo libraries, scan, wait, capture evidence
photo plex-spike observe --out docs/gsd-304-plex-evidence.json --timeout 180

# 3. Delete both libraries and the whole test tree, list what was removed
photo plex-spike cleanup --report docs/gsd-304-plex-cleanup.json
```

`--host` defaults to `nas_host` from user config (`lewinarchives`), and
`--plex-url` defaults to `http://lewinarchives.local:32400` (override with
`PLEX_URL`). The token is read from `PLEX_TOKEN` and sent in a header, never
in a URL or a file. `photo plex-spike setup` cleans the path first and refuses
any root that is not under one of the two allowed test roots
(`/volume1/Media/Scratch/gsd-304-plex-test` by default, or
`/volume1/Photo Archive/domestic-soul-sniper/plex-test`), and refuses any path
that contains a `..` segment.

## Evidence and current state

Raw capture: `docs/gsd-304-plex-evidence.json` (section attributes, scan
history, permission probe, endpoint responses), `docs/gsd-304-plex-setup.json`
(file checksums and EXIF snapshots).

Removed by cleanup (2026-12-19, full list in the GSD-304 cleanup comment):

- Plex photo libraries `GSD-304 Test A` (key 11) at
  `/volume1/Media/Scratch/gsd-304-plex-test/A` and `GSD-304 Test B` (key 12)
  at `/volume1/Media/Scratch/gsd-304-plex-test/B`.
- 12 directories and 18 files under `/volume1/Media/Scratch/gsd-304-plex-test`:
  6 JPEGs in tree A; the same 6 JPEGs + 6 RAWs in tree B.
- Checked afterwards: the test root is gone and Plex lists only the five
  normal libraries (Film, Television, Music, Photos, YouTube).

No file under `/volume1/Family Photos` or `/volume1/Media` outside the test
root was written, renamed, tagged, or deleted. The sample RAFs were only
opened for reading over SSH.

The permission probe shows why the Scratch root works: both
`PlexMediaServer` and `plex` inherit read/traverse from `/volume1/Media` and
`/volume1/Media/Scratch` (777 `admin:users`), while
`/volume1/Photo Archive/domestic-soul-sniper` (owner `jd`) does not grant
them access.

## First run (2026-12-18, control-folder path): blocked

The first run created the same two libraries (keys 9 and 10) and the same 18
files under `/volume1/Photo Archive/domestic-soul-sniper/plex-test`. Both
scans returned zero items because Plex's service users had no read or
traverse permission on `/volume1/Photo Archive` (555 `root:root`) or the
control folder (777 `jd:users`). Those libraries and that tree were deleted;
`docs/gsd-304-plex-cleanup.json` holds that first cleanup record (12
directories, 18 files removed, root gone afterwards). Nothing was changed on
the share permissions.

## Cleanup finished

The layout was approved on GSD-304 and the cleanup ran on 2026-12-19:

1. `photo plex-spike cleanup` deleted libraries 11 and 12 and the Scratch
   test tree (12 directories, 18 files). The per-file list is in the GSD-304
   cleanup comment on the issue.
2. `docs/gsd-304-plex-cleanup.json` holds the first-run cleanup record (the
   Photo Archive path attempt); its list is kept as the record of that run.
3. Nothing else was created or left behind. Nothing in production was
   touched.
