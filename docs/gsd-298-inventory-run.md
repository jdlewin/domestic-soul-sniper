# GSD-298: full backlog metadata inventory run, folder by folder

Run date: 2026-12-18 (EST), 16:26 to 16:49 local (23 min wall, no failures)
Host: `lewinarchives` (Synology DSM, read-only user `larry`; the only writes went to
the control folder `/volume1/Photo Archive/domestic-soul-sniper/catalog/`)
Catalog: `~/.local/share/domestic-soul-sniper/catalog.db` (schema v3, 160 MB after the run)
Run from a Mac checkout plus SSH; no dependency on any other machine.

## Result in one line

- `Unprocessed Photos`: **358,151 files, 2,959.620 GB** across 36 top-level folders + root files chunk.
- `tommy` (`/volume1/Photo Archive/tommy`): **117 files, 3.007 GB** (115 CR2 + 2 JPG).
- Whole catalog: **358,268 files, 2,962.627 GB**, 3,987 folder-months.
- Every top-level chunk is `completed` in `scan_chunks`; a repeat pass reports `up_to_date`.

## Commands to reproduce

```bash
cd ~/Projects/domestic-soul-sniper && source .venv/bin/activate
ROOT="/volume1/Family Photos/Unprocessed Photos"

# one top-level folder at a time (smallest first), then report + snapshot push
for c in 1969 1969-12-foxtrot 2000 2002 2003 2004 2005 2006 2007 2008 2009 \
         2010 2011 2012 2013 2014 2015 2016 2017 2018 2019 2020 2021 2022 \
         "Cronin Scans" "Dad Scans" "Dad's Pictures" "Mommy Flickr Backup" \
         "Narrative Clip" Upload-zulu Wallpapers "Water Polo Scans" \
         downloaded-smart-previews "old memory stick dump" sorter \
         "wine receipts-iron_dragon" .; do
  photo catalog scan-remote "$ROOT" --chunk "$c" --json
  photo catalog report --source "Unprocessed Photos" --chunk "$c" --json
  photo catalog snapshot --push --json
done

# second source, CR2 pile, metadata only
photo catalog scan-remote "/volume1/Photo Archive/tommy" --chunk . --json
photo catalog report --source tommy --json
photo catalog snapshot --push --json

# completion proof: nothing pending, everything skipped
photo catalog scan-remote "$ROOT" --json      # -> up_to_date, 36 skipped
photo catalog scan-remote "/volume1/Photo Archive/tommy" --json  # -> up_to_date, 1 skipped

# full totals and the months ranking
photo catalog report --json
photo catalog months --sort bytes --json
photo catalog months --sort count --json
```

Host and interpreter come from config (`nas_host`, default `lewinarchives`;
`nas_python`, default `python3`). No parallel scans: each pass walked one chunk.

## Per-folder results (`Unprocessed Photos`)

GB is the sum of all file bytes in the folder (images + video + other), divided by 1e9.
Wall is the end-to-end time for that folder: scan-remote, report and snapshot push.
`Snapshot` is the id pushed to `/volume1/Photo Archive/domestic-soul-sniper/catalog/`
right after that folder finished, so any machine can resume from it.

| Folder (chunk) | Files | Images | Videos | Other | GB | Top formats | Wall (s) | Snapshot |
|---|---:|---:|---:|---:|---:|---|---:|---|
| `1969` | 6,414 | 5,225 | 1,186 | 3 | 180.117 | mov 918, mp4 198, mts 44 | 2.6 | `20261218T212627Z` |
| `1969-12-foxtrot` | 0 | 0 | 0 | 0 | 0.000 | - | 5.0 | `20261218T212724Z` |
| `2000` | 59 | 57 | 0 | 2 | 0.445 | jpg 57, lua 2 | 10.0 | `20261218T212948Z` |
| `2002` | 420 | 420 | 0 | 0 | 0.211 | jpg 420 | 12.0 | `20261218T212959Z` |
| `2003` | 2,332 | 2,332 | 0 | 0 | 0.942 | jpg 2332 | 13.0 | `20261218T213013Z` |
| `2004` | 2,873 | 2,873 | 0 | 0 | 3.916 | jpg 2674, psd 199 | 16.0 | `20261218T213026Z` |
| `2005` | 7,672 | 7,574 | 17 | 81 | 23.506 | nef 2356, jpg 5110, mp4 17 | 40.0 | `20261218T213107Z` |
| `2006` | 10,917 | 10,908 | 9 | 0 | 53.898 | nef 8346, jpg 2552, mp4 9 | 33.0 | `20261218T213137Z` |
| `2007` | 15,676 | 15,675 | 1 | 0 | 52.007 | nef 7957, jpg 7718, mp4 1 | 96.0 | `20261218T213308Z` |
| `2008` | 11,818 | 11,767 | 48 | 3 | 77.685 | cr2 2950, jpg 6870, tif 302 | 72.0 | `20261218T213422Z` |
| `2009` | 11,793 | 11,385 | 376 | 32 | 261.823 | cr2 6564, mov 338, mp4 36 | 32.0 | `20261218T213452Z` |
| `2010` | 8,604 | 8,223 | 232 | 149 | 181.576 | cr2 4651, mov 187, jpg 3384 | 24.0 | `20261218T213517Z` |
| `2011` | 11,907 | 11,537 | 221 | 149 | 174.842 | cr2 2334, mov 109, jpg 7606 | 30.0 | `20261218T213544Z` |
| `2012` | 28,003 | 27,661 | 336 | 6 | 130.807 | tif 578, jpg 25308, cr2 1193 | 47.0 | `20261218T213627Z` |
| `2013` | 40,553 | 39,358 | 1,182 | 13 | 239.725 | cr2 3085, mov 863, jpg 34290 | 90.0 | `20261218T213740Z` |
| `2014` | 50,668 | 48,539 | 2,031 | 98 | 286.978 | mov 1940, jpg 39893, cr2 1849 | 106.0 | `20261218T213929Z` |
| `2015` | 27,300 | 25,972 | 1,318 | 10 | 169.578 | mov 1316, jpg 25357, png 602 | 54.0 | `20261218T214023Z` |
| `2016` | 11,374 | 10,257 | 1,075 | 42 | 183.057 | mov 1032, jpg 9259, m4v 7 | 71.0 | `20261218T214132Z` |
| `2017` | 22,001 | 20,480 | 1,507 | 14 | 225.998 | mov 1402, jpg 17831, dng 521 | 58.0 | `20261218T214227Z` |
| `2018` | 11,522 | 10,939 | 570 | 13 | 73.937 | mov 536, jpg 9908, nef 162 | 64.0 | `20261218T214317Z` |
| `2019` | 17,701 | 17,493 | 174 | 34 | 184.409 | dng 4052, jpg 11936, mov 166 | 62.0 | `20261218T214431Z` |
| `2020` | 17,765 | 16,927 | 815 | 23 | 152.533 | mov 781, dng 1396, jpg 8281 | 62.0 | `20261218T214530Z` |
| `2021` | 11,712 | 11,213 | 486 | 13 | 187.722 | raf 2105, mov 463, heic 5525 | 61.0 | `20261218T214630Z` |
| `2022` | 4,901 | 4,628 | 266 | 7 | 47.256 | raf 390, mov 266, heic 2842 | 64.0 | `20261218T214730Z` |
| `Cronin Scans` | 45 | 45 | 0 | 0 | 0.014 | jpg 45 | 11.0 | `20261218T212937Z` |
| `Dad Scans` | 251 | 251 | 0 | 0 | 7.657 | tif 251 | 11.0 | `20261218T212926Z` |
| `Dad's Pictures` | 1,248 | 1,225 | 23 | 0 | 7.327 | jpg 1225, mov 23 | 11.0 | `20261218T212847Z` |
| `Mommy Flickr Backup` | 11,048 | 5,524 | 0 | 5,524 | 8.854 | jpg 5430, png 94, json 5524 | 29.0 | `20261218T212914Z` |
| `Narrative Clip` | 1,346 | 449 | 0 | 897 | 0.269 | jpg 449, snap 449, json 448 | 9.0 | `20261218T212837Z` |
| `Upload-zulu` | 261 | 182 | 79 | 0 | 17.167 | mov 78, jpg 134, mp4 1 | 9.0 | `20261218T212819Z` |
| `Wallpapers` | 7 | 7 | 0 | 0 | 0.015 | jpg 7 | 9.0 | `20261218T212752Z` |
| `Water Polo Scans` | 106 | 106 | 0 | 0 | 0.019 | jpg 106 | 9.0 | `20261218T212801Z` |
| `downloaded-smart-previews` | 3 | 3 | 0 | 0 | 0.003 | jpg 2, cr2 1 | 9.0 | `20261218T212810Z` |
| `old memory stick dump` | 169 | 148 | 21 | 0 | 3.630 | cr2 72, mp4 20, mov 1 | 9.0 | `20261218T212828Z` |
| `sorter` | 84 | 46 | 33 | 5 | 0.863 | mp4 33, png 10, 3gp-2 1 | 8.0 | `20261218T212744Z` |
| `wine receipts-iron_dragon` | 9,598 | 5,259 | 134 | 4,205 | 20.834 | mp4 132, jpg 5012, zip 1 | 16.0 | `20261218T212734Z` |
| `.` | 0 | 0 | 0 | 0 | 0.000 | - | 39.0 | `20261218T214825Z` |
| **Total** | **358,151** | **334,688** | **12,140** | **11,323** | **2,959.620** | | | |

### Second source: `tommy` (Canon CR2)

| Chunk | Files | Images | Videos | Other | GB | By format | Wall (s) | Snapshot |
|---|---:|---:|---:|---:|---:|---|---:|---|
| `.` | 117 | 117 | 0 | 0 | 3.007 | cr2 115 (2.999 GB), jpg 2 (0.008 GB) | 9.0 | `20261218T214923Z` |

Full per-folder by-format breakdowns are in `docs/gsd-298-inventory-run.json`.

## Full catalog by format (both sources)

| Ext | Files | GB |
|---|---:|---:|
| mov | 10,481 | 1,231.676 |
| cr2 | 23,045 | 534.139 |
| jpg | 245,093 | 460.449 |
| dng | 6,270 | 173.981 |
| nef | 26,574 | 151.497 |
| raf | 3,256 | 149.354 |
| tif | 1,525 | 82.972 |
| mp4 | 1,376 | 69.735 |
| heic | 15,038 | 30.058 |
| mts | 170 | 21.795 |
| rw2 | 1,485 | 19.365 |
| png | 11,569 | 15.755 |
| m4v | 67 | 8.996 |
| psd | 752 | 7.437 |
| zip | 1 | 2.152 |
| crw | 163 | 1.119 |
| avi | 1 | 0.734 |
| raw | 27 | 0.555 |
| wmv | 30 | 0.267 |
| 3gp | 15 | 0.167 |

## Skips, stubs, unreadable paths

- Unreadable paths: none. Every chunk finished with an empty `skipped` list.
- `1969-12-foxtrot` holds only `@eaDir/` and `Thumbs.db`, both excluded by the
  scanner, so it reports 0 files and still completes. Same for the root chunk `.`
  (only `.DS_Store`). Named skips, not failures.
- `/volume1/Photo Archive/#recycle` was not scanned (permission denied for user
  `larry`, out of scope for this run). `@eaDir` resource stubs are excluded, so
  counts are real files only (`stubs` = 0).
- `scan_chunks` keeps the four pilot sub-chunks from GSD-293 (`2016/12`,
  `2016/2016-12`, `2020/03`, `2003/2003-03`) beside the 37 top-level chunks. Rows
  are keyed by `(source, relative_path)` and upserted, so no duplicates.

## Independent cross-check against the NAS

A second, separate walk of each root on the NAS (Python `os.walk` over SSH, same
exclusions as `nas_scan.py`) compared every path and size with the catalog:

- `Unprocessed Photos`: find 358,151 files / 2,959,619,784,253 bytes vs catalog 358,151 files / 2,959,619,784,253 bytes; missing 0, extra 0, size mismatches 0.
- `tommy`: find 117 files / 3,007,409,192 bytes vs catalog 117 files / 3,007,409,192 bytes; missing 0, extra 0, size mismatches 0.

Per top-level folder, file count, byte total and per-extension counts matched for
every folder except one dotfile, `2011/2011-06/.BridgeSort`: the catalog records a
leading-dot name as having no extension, the check script read `bridgesort`. Counts
and bytes still match.

## Completion proof

```text
$ photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" --json
up_to_date  chunks_completed=0  chunks_skipped=36  chunks=36
$ photo catalog scan-remote "/volume1/Photo Archive/tommy" --json
up_to_date  chunks_completed=0  chunks_skipped=1  chunks=1
```

## Months ranking (folder-months, all sources)

`photo catalog months` ranks all 3,987 folder-months (358,268 files, 2,962.627 GB).

Top 10 by bytes:

| Rank | Source | Folder-month | Files | GB |
|---:|---|---|---:|---:|
| 1 | Unprocessed Photos | 1969/0001-12-iron_dragon | 5,107 | 174.454 |
| 2 | Unprocessed Photos | 2014/2014-03 | 11,966 | 84.482 |
| 3 | Unprocessed Photos | 2009/2009-09 | 1,776 | 77.660 |
| 4 | Unprocessed Photos | 2009/2009-10 | 1,976 | 67.885 |
| 5 | Unprocessed Photos | 2013/2013-09 | 6,642 | 67.150 |
| 6 | Unprocessed Photos | 2011/2011-06 | 3,162 | 66.630 |
| 7 | Unprocessed Photos | 2019/2019-09 | 2,161 | 61.515 |
| 8 | Unprocessed Photos | 2021/10 | 1,931 | 51.177 |
| 9 | Unprocessed Photos | 2009/2009-06 | 2,230 | 40.111 |
| 10 | Unprocessed Photos | 2021/03 | 1,146 | 38.742 |

Top 10 by file count:

| Rank | Source | Folder-month | Files | GB |
|---:|---|---|---:|---:|
| 1 | Unprocessed Photos | 2014/2014-03 | 11,966 | 84.482 |
| 2 | Unprocessed Photos | 2013/2013-09 | 6,642 | 67.150 |
| 3 | Unprocessed Photos | 2013/2013-04 | 5,930 | 11.782 |
| 4 | Unprocessed Photos | Mommy Flickr Backup | 11,048 | 8.854 |
| 5 | Unprocessed Photos | 2019/January | 5,486 | 8.789 |
| 6 | Unprocessed Photos | 2019/2019-zulu | 5,199 | 30.295 |
| 7 | Unprocessed Photos | 2008/2008-12-tango | 4,966 | 12.806 |
| 8 | Unprocessed Photos | 2007/2007-03-tango | 4,683 | 5.606 |
| 9 | Unprocessed Photos | 2014/2014-04 | 4,339 | 23.029 |
| 10 | Unprocessed Photos | 1969/0001-12-iron_dragon | 5,107 | 174.454 |

## Notes and what is left

- `scan_chunks.total_bytes` counts image bytes only; video and other bytes live in
  `video_bytes` / the file rows. Every table above and `report --json` `gb` use the
  sum across all file classes (`all_bytes`).
- Snapshots: one per folder pushed to the NAS control folder, 46 snapshot
  directories / 1.3 GB there after the run, 160 MB catalog locally. The latest
  snapshot (`20261218T214923Z`) carries all 358,268 rows.
- Scoreboard rows (GSD-297) are not built yet: the per-folder numbers live in this
  file, `docs/gsd-298-inventory-run.json`, and the issue comments.
- Follow-up: run the duplicate-candidate hashing pass (GSD-295, branch
  `agent/gsd-295`) over the full catalog and post total reclaimable GB. That pass
  reads file contents, so it is its own run.
