# GSD-295: exact-duplicate pilot — 2003-03, 2016-12 and 2020-03

Run date: 2026-12-18 (EST)
Host: `lewinarchives` (SSH alias from config `nas_host`, default `lewinarchives`)
Root: `/volume1/Family Photos/Unprocessed Photos` (read-only; user `larry`)
Catalog: `~/.local/share/domestic-soul-sniper/catalog.db`
Control-folder report: `/volume1/Photo Archive/domestic-soul-sniper/dupes/`

Nothing was moved, renamed, tagged or deleted. The hash pass only opens the
candidate files read-only, one folder per SSH round trip.

## Commands to reproduce

```bash
cd ~/Projects/domestic-soul-sniper
source .venv/bin/activate

# 1. candidates: catalog rows grouped by identical size (catalog only, no reads)
photo catalog dupes candidates --source "Unprocessed Photos" --json

# 2. hash the pilot months, one folder at a time, resumable per file
photo catalog dupes hash --source "Unprocessed Photos" --month 2003-03 --json
photo catalog dupes hash --source "Unprocessed Photos" --month 2020-03 --json
photo catalog dupes hash --source "Unprocessed Photos" --month 2016-12 --json

# rerun proves resume: 182 already hashed, 0 new, 0.15 s
photo catalog dupes hash --source "Unprocessed Photos" --month 2016-12 --json

# 3. report + push to the NAS control folder dupes/
photo catalog dupes report --source "Unprocessed Photos" --push --json
```

## Independent NAS-side cross-check

```bash
ssh lewinarchives 'sha256sum "/volume1/Family Photos/Unprocessed Photos/2016/2016-12/2016-12-25 09.01.44.mov" \
  "/volume1/Family Photos/Unprocessed Photos/2003/2003-03/2003-03-07T15-48-09.JPG"'
```

Output matched the catalog rows exactly:

- `2016-12-25 09.01.44.mov` -> `c1be4bb447c748809da4361e8a69ababa2ef37a3871252f4f296bac3777d6d41`
- `2003-03-07T15-48-09.JPG` -> `3a4cfb52829824c8673a0790affc5174955dca669a47dad34449ca71b6f58ef9`

## Results

| Month | Candidate files | Bytes hashed | Wall time | Exact groups | Extra copies | Reclaimable |
|---|---:|---:|---:|---:|---:|---:|
| 2003-03 | 12 | 1,662,464 | 3.2 s | 3 | 9 | 1,246,848 B (0.001 GB) |
| 2020-03 | 14 | 123,721,093 | 5.2 s | 5 | 5 | 6,938,711 B (0.007 GB) |
| 2016-12 | 182 | 18,815,287,957 | 4 m 12 s | 91 | 90 | 9,404,888,578 B (9.405 GB) |
| **All** | **208** | **18,940,671,514** | 4 m 21 s | **98** | **104** | **9,413,074,137 B (9.413 GB)** |

Candidate ceiling before hashing: 101 size groups, 208 files, 9.471 GB. After
hashing: 98 exact groups, 104 extra copies, 9.413 GB confirmed reclaimable.
`hashed_at` spans 2026-12-18T20:52:47Z to 2026-12-18T20:57:50Z.

Three size groups turned out to be different bytes, so they are not
duplicates (same-size candidates, different sha256):

| Size | Files | First 8 of sha256 |
|---:|---|---|
| 50,549,248 | `2020/03/DSCF4619.RAF`, `2020/03/DSCF4644.RAF` | `731e1d52`, `38152698` |
| 5,510,763 | `2016/2016-12/2016-12-03 16.15.21.jpg`, `2020/03/IMG_1328.JPG` | `36258815`, `c3160428` |
| 1,614,225 | `2020/03/IMG_0221-2.jpg`, `2020/03/IMG_0222-2.jpg` | `13dc6b3b`, `fd73dad8` |

98 exact groups: 95 groups with 2 copies and 3 groups with 4 copies (the
2003-03 `-1` / `-2` / `-theta` frames).

### Largest exact-duplicate groups (reclaimable = size x (copies - 1))

| Size (bytes) | Copies | Reclaimable (GB) | Keeper |
|---:|---:|---:|---|
| 625,409,552 | 2 | 0.625 | `2016/2016-12/2016-12-25 09.01.44.mov` |
| 500,699,523 | 2 | 0.501 | `2016/2016-12/2016-12-25 08.19.11.mov` |
| 489,287,122 | 2 | 0.489 | `2016/2016-12/2016-12-25 09.42.11.mov` |
| 481,088,105 | 2 | 0.481 | `2016/2016-12/2016-12-25 09.39.45.mov` |
| 397,740,749 | 2 | 0.398 | `2016/2016-12/2016-12-25 08.31.11.mov` |

A 4-copy example: size 171,350 in `2003/2003-03` — keeper
`2003-03-08T00-14-11.JPG`, copies `2003-03-08T00-14-11-1.JPG`,
`-2.JPG`, `-theta.JPG` (3 x 171,350 B reclaimable).

## Keeper rule (implemented; for human approval before any deletion issue)

First rule that decides wins:

1. a path a session already references (`session_ref` is set) — work in
   progress keeps its source;
2. earliest year folder (2016 before 2020 before 2021; undated last);
3. shortest path;
4. alphabetical path.

The rule is recorded as `keeper_rule` in every report, and each file in a group
carries `role: keeper` or `role: copy`. Reclaimable bytes are attributed to the
folder-month of each non-keeper copy. No file was deleted in GSD-295.

## Outputs

- Catalog rows updated: `sha256` + `hashed_at` for 208 candidate files.
- NAS control folder: `/volume1/Photo Archive/domestic-soul-sniper/dupes/dupes-report.json`
  and `dupes-report.md` (read back and verified on the NAS).
- Code + tests: `src/domestic_soul_sniper/dupes.py`, `tests/test_dupes.py`,
  CLI `photo catalog dupes candidates|hash|report`.
