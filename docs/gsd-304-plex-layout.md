# GSD-304: Plex layout test for finished JPEGs and kept RAWs

Status: **blocked before layout evidence** — Plex cannot read the NAS control
folder path. Test libraries and test files were created, scanned, and removed.
No production folder or original was changed.

Run date: 2026-12-18 (EST)
Host: `lewinarchives` (LewinArchives, Synology DSM, aarch64)
Plex: `http://lewinarchives.local:32400` (server 1.41.5.9626)
Control root: `/volume1/Photo Archive/domestic-soul-sniper/plex-test`
Source RAFs (read-only): `/volume1/Family Photos/Unprocessed Photos/2020/03/`
and `/volume1/Family Photos/Unprocessed Photos/2021/April/`

## What blocked the test

Both test Plex libraries were created and scanned to completion. Each scan
returned zero items:

```xml
<MediaContainer size="0" ... librarySectionID="9" librarySectionTitle="GSD-304 Test A" ...>
</MediaContainer>
<MediaContainer size="0" ... librarySectionID="10" librarySectionTitle="GSD-304 Test B" ...>
</MediaContainer>
```

Plex's service users (`PlexMediaServer` and `plex`) do not appear in the ACL on
the path they must traverse to reach the test tree:

| Path | Mode / owner | Plex ACE? |
|---|---|---|
| `/volume1` | 755 `root:root` | n/a |
| `/volume1/Photo Archive` | 555 `root:root` | no (`PlexMediaServer` no, `plex` no) |
| `/volume1/Photo Archive/domestic-soul-sniper` | 777 `jd:users` | no (owner `jd`; adding an ACE as `larry` returns `Access deny`) |
| `/volume1/Photo Archive/domestic-soul-sniper/plex-test` | 777 `larry:users` | yes, added inside the allowed test tree |
| `/volume1/Media/Photos` (for comparison) | 777 `admin:users` | yes, inherited from `/volume1/Media` ACL |

The test script added a read-only ACL entry for `PlexMediaServer` and `plex`
to every directory and file inside `plex-test` (the only allowed write area),
but it cannot change the ACL on the share or on the control folder itself.
The issue's safety rule says to change nothing outside the control folder, so
the test stopped here rather than widening permissions.

**Unblock request:** give the Plex service users read/traverse access on
`/volume1/Photo Archive` and `/volume1/Photo Archive/domestic-soul-sniper`
(or approve running the throwaway libraries from a Plex-readable scratch
folder). Then rerun step 1 and step 2 below.

No layout recommendation is posted yet: the issue says to decide from what
Plex actually shows, not from a guess. The test data and script are ready.

## Test tree built (inside control folder only)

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

# 1. Build the two throwaway trees under the control folder
photo plex-spike setup --manifest docs/gsd-304-plex-setup.json

# 2. Create the two Plex photo libraries, scan, wait, capture evidence
photo plex-spike observe --out docs/gsd-304-plex-evidence.json --timeout 180

# 3. Delete both libraries and the whole test tree, list what was removed
photo plex-spike cleanup --report docs/gsd-304-plex-cleanup.json
```

`--host` defaults to `nas_host` from user config (`lewinarchives`), and
`--plex-url` defaults to `http://lewinarchives.local:32400` (override with
`PLEX_URL`). The token is read from `PLEX_TOKEN` and sent in a header, never
in a URL or a file. `photo plex-spike setup` refuses any root outside
`/volume1/Photo Archive/domestic-soul-sniper/plex-test`.

## Evidence and cleanup

Raw capture: `docs/gsd-304-plex-evidence.json` (section attributes, scan
history, permission probe, endpoint responses), `docs/gsd-304-plex-setup.json`
(file checksums and EXIF snapshots), cleanup record:
`docs/gsd-304-plex-cleanup.json`.

Created:

- Plex photo libraries `GSD-304 Test A` (key 9) at `.../plex-test/A` and
  `GSD-304 Test B` (key 10) at `.../plex-test/B` (creation POST returned HTTP
  201; both pointed at the control-folder test trees).
- 12 directories and 18 files under `/volume1/Photo Archive/domestic-soul-sniper/plex-test`:
  6 JPEGs in tree A; the same 6 JPEGs + 6 RAWs in tree B.

Deleted:

- Both Plex test libraries (keys 9 and 10), verified absent afterwards.
  The five production libraries were unchanged afterwards: Film, Television,
  Music, Photos, YouTube.
- The entire `plex-test` tree: 12 directories and all 18 files listed in
  `docs/gsd-304-plex-cleanup.json` (sizes 710 KB–853 KB per JPEG and
  50.45–50.55 MB per RAF), then the parent `plex-test` directory removed too.
  `test -e /volume1/Photo Archive/domestic-soul-sniper/plex-test` now reports
  missing; the control folder contains only `catalog`, `dupes`,
  `gsd-313-probe`, and `sessions` again.

No file under `/volume1/Family Photos` or `/volume1/Media` was written,
renamed, tagged, or deleted. The sample RAFs were only opened for reading
over SSH; their sizes and timestamps are unchanged.

The setup run added Plex read ACL entries to 31 paths inside `plex-test`
(12 dirs + 18 files + root) for both `PlexMediaServer` and `plex`. The missing
layer remains the parent share/control-folder ACL (owner `jd`).

## Next step after unblock

1. After the Plex read permission is granted, rerun `photo plex-spike setup`
   and `photo plex-spike observe`.
2. Post the layout recommendation on GSD-304 from the resulting photo/album
   counts, RAW presence, folder presentation, and wrong-date behavior.
3. Run `photo plex-spike cleanup` again and record the second cleanup list.
