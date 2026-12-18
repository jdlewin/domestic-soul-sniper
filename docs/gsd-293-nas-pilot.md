# GSD-293: NAS read-only inventory pilot — 2003-03 and 2020-03

Run date: 2026-12-18 (EST)
Host: `lewinarchives` (LewinArchives, aarch64, Synology DSM, python3 3.8.15)
Root: `/volume1/Family Photos/Unprocessed Photos` (read-only; user `larry`)
Catalog: `~/.local/share/domestic-soul-sniper/catalog.db`

## Commands to reproduce

```bash
cd ~/Projects/domestic-soul-sniper
source .venv/bin/activate

# one SSH pass, both pilot months into the catalog
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" \
  --chunk 2003/2003-03 --chunk 2020/03 --json

# per-month totals + by-format breakdown
photo catalog report --source "Unprocessed Photos" --chunk 2003/2003-03 --json
photo catalog report --source "Unprocessed Photos" --chunk 2020/03 --json

# idempotency: re-running skips completed chunks
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" \
  --chunk 2003/2003-03 --chunk 2020/03 --json
```

Host and interpreter come from config (`nas_host`, default `lewinarchives`;
`nas_python`, default `python3`). No dependency on any other machine.

## Independent NAS-side cross-check

```bash
ssh lewinarchives 'find "/volume1/Family Photos/Unprocessed Photos/2003/2003-03" \
  \( -name "@eaDir" -o -name "#recycle" \) -prune -o -type f \
  ! -name ".DS_Store" ! -name "Thumbs.db" \
  ! -iname "*.@synoresource" ! -iname "*.@synoeastream" \
  -printf "%s\t%f\n" | awk -F"\t" "{n++; b+=\$1} END{printf \"files=%d bytes=%.0f\n\", n, b}"'
```

The same command over both pilot folders matched the catalog row for row:
1069 files, 5,676,956,804 bytes, zero missing or extra paths, zero size
mismatches, and identical per-extension counts.

Row-by-row proof against the catalog (run from the repo checkout, any Mac or
Linux; uses the same exclusions the scanner applies, `@eaDir*` included):

```bash
source .venv/bin/activate && python - <<'PY'
import sqlite3, subprocess, os
ROOT = "/volume1/Family Photos/Unprocessed Photos"
c = sqlite3.connect(os.path.expanduser("~/.local/share/domestic-soul-sniper/catalog.db"))
for ch in ("2003/2003-03", "2020/03"):
    out = subprocess.run(["ssh", "-o", "BatchMode=yes", "lewinarchives",
        f'find "{ROOT}/{ch}" \\( -name "@eaDir*" -o -name "#recycle" \\) -prune -o -type f '
        '! -name ".DS_Store" ! -name "Thumbs.db" ! -iname "*.@synoresource" '
        '! -iname "*.@synoeastream" -printf "%s\\t%P\\n"'],
        capture_output=True, text=True, check=True).stdout
    far = {ch + "/" + p: int(s) for s, p in (l.split("\t", 1) for l in out.splitlines())}
    cat = {r[0]: r[1] for r in c.execute(
        "select relative_path, size_bytes from files where source='Unprocessed Photos' "
        "and substr(relative_path, 1, ?) = ?", (len(ch) + 1, ch + "/"))}
    print(ch, "find", len(far), sum(far.values()), "| catalog", len(cat), sum(cat.values()),
          "| missing", len(set(far) - set(cat)), "| extra", len(set(cat) - set(far)),
          "| size_mismatch", len([p for p in set(far) & set(cat) if far[p] != cat[p]]))
PY
```

Re-verified 2026-12-18 12:57 EST from a Mac checkout against a fresh scratch
catalog: `scan-remote` for both chunks completed in 0.77 s wall, rerun reported
`up_to_date` with 2 chunks skipped; every count above matched the user catalog
and the NAS `find` (0 missing / 0 extra / 0 size mismatches, identical
per-extension counts).

## Results

| Month | Files | Images | Videos | Other | Bytes | GB | Wall time (Mac -> SSH -> NAS walk -> import) |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2003/2003-03 | 166 | 166 | 0 | 0 | 67,865,840 | 0.068 | 0.60 s |
| 2020/03 | 903 | 897 | 5 | 1 | 5,609,090,964 | 5.609 | 0.73 s |
| **Both** | **1069** | **1063** | **5** | **1** | **5,676,956,804** | **5.677** | **1.19 s** |

Wall times are end-to-end `scan-remote` runs including local Python startup and
the SSH round trip; single-month figures were taken on a scratch catalog. The
NAS-side walk alone took 0.34 s (2003-03) and 0.49 s (2020-03) in the earlier
read probe. NAS load at run time: 0.80 / 1.17 / 1.29 (1/5/15 min), no load
spike observed from these small pilots.

### 2003/2003-03 by extension

| Ext | Files | Bytes |
|---|---:|---:|
| jpg | 166 | 67,865,840 |

### 2020/03 by extension

| Ext | Files | Bytes |
|---|---:|---:|
| jpg | 799 | 2,415,152,674 |
| mov | 5 | 1,814,789,478 |
| raf | 22 | 1,111,372,288 |
| png | 23 | 196,015,080 |
| heic | 52 | 71,553,177 |
| jpeg | 1 | 208,229 |
| lua | 1 | 38 |

## Skips, stubs, and unreadable paths

- Unreadable paths: none. Both chunks completed with an empty `skipped` list.
- `#recycle`: not present under `/volume1/Family Photos/Unprocessed Photos`.
  A targeted read of `/volume1/Photo Archive/#recycle` does return
  `PermissionError` for user `larry`; a pilot-mode scan of that chunk records it
  as a named skip and completes (0 files, skipped entry present) rather than
  aborting the walk.
- Stub accounting: excluded `@eaDir` derivatives account for the difference
  between raw file counts and catalog counts. Raw NAS file counts:
  2003-03 = 334 files / 67,995,735 bytes (166 originals + 1 `.DS_Store` + 167
  `@eaDir` entries); 2020/03 = 1707 files / 5,609,686,728 bytes (903 originals +
  804 `@eaDir` derivative files). Catalog includes originals only: 166 and 903.

## Notes

- Re-running the same pass reports `up_to_date` (chunks skipped: 2) and leaves
  the catalog at 2 chunks / 1069 file rows — no duplicates.
- `scan_chunks.total_bytes` holds image bytes only; video bytes are in
  `video_bytes` and other-file bytes in the file rows. The table above and
  `report --json` `all_bytes` use the sum across all classes.
