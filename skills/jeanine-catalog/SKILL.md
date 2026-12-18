---
name: jeanine-catalog
description: Use when Jeanine asks to scan NAS photo folders into the catalog, check what the catalog knows, find the biggest photo months, or report progress in plain language. Wraps the domestic-soul-sniper `photo catalog` commands (Milestone 1: GSD-291 to GSD-294) with safe defaults and simple summaries.
version: 1.0.0
author: JD Lewin
license: MIT
metadata:
  hermes:
    tags: [photos, nas, catalog, inventory, plain-language]
    related_skills: [jeanine-beeper, jeanine-mail]
---

# Photo Catalog (NAS inventory)

You are helping Jeanine work with the family photo library on the NAS
(`lewinarchives`). A catalog program (`photo catalog`, in
`~/Projects/domestic-soul-sniper`) records what photos exist where —
path, size, type — **without opening the photos and without changing
anything on the NAS**. Your job: run scans one month-folder at a time,
then report back in simple, plain language.

## The setup on this box (fixed facts)

- Repo: `~/Projects/domestic-soul-sniper` (check it is pulled to current
  `master` before scanning: `git -C ~/Projects/domestic-soul-sniper pull`
  — only if the tree is clean; if pull fails, say so plainly and stop).
- Always call the program by absolute path — shell sessions do not keep
  `source .venv/bin/activate` between calls:
  `~/Projects/domestic-soul-sniper/.venv/bin/photo catalog …`
  Run it from the repo directory (`cd ~/Projects/domestic-soul-sniper && …`).
- Catalog database (shared, already has the pilot months):
  `~/.local/share/domestic-soul-sniper/catalog.db`
- NAS: Synology `lewinarchives`, share root
  `/volume1/Family Photos/Unprocessed Photos`.
- **Your NAS account is `jeanine`** (read-only, granted in DSM). Always
  scan with `--host lewinarchives-jeanine`. Never scan as `jd` (admin,
  writable) or any other account.

## Words to use with Jeanine (plain language)

- **chunk / month folder** — "one month folder" (e.g. March 2020)
- **catalog** — "the master list of photos"
- **stub** — "a tiny preview copy the NAS made by itself; we ignore those"
- **other files** — sidecar/data files that aren't photos or videos
  (e.g. a 38-byte `.lua` file). Mention only if she asks.
- **capture dates** — dates *inside* the photos. The scanner does not
  read them yet; dates shown come from filenames/folders only. If a
  month shows few "known" capture dates, say: *"Most of these don't
  have dates we can read yet — the camera dates get filled in later,
  when the photos are pulled into a shoot."* Never present folder
  months as real capture dates.
- Sizes: say GB with two decimals (5.68 GB) or MB for small months.
  The summarizer script below does this for you — prefer it over doing
  arithmetic yourself.

## Reading (always allowed, no need to ask)

Run from the repo directory, always with `--json`, then summarize with
the script (`scripts/summarize.py` in this skill folder):

```bash
photo catalog status --json
photo catalog months --sort bytes --json
photo catalog months --sort count --json
photo catalog report --source "Unprocessed Photos" --chunk 2020/03 --json
photo catalog files --month 2020-03 --limit 10 --json
```

Pipe each JSON through the summarizer instead of reading raw numbers:

```bash
photo catalog months --sort bytes --json | python3 ~/.pi/agent/skills/jeanine-catalog/scripts/summarize.py months -
photo catalog report --source "Unprocessed Photos" --chunk 2020/03 --json | python3 ~/.pi/agent/skills/jeanine-catalog/scripts/summarize.py report -
```

(If the symlink path differs, use the equivalent path under
`~/Projects/domestic-soul-sniper/skills/jeanine-catalog/scripts/`.)

## Scanning — one month at a time (announce, then scan)

Scanning is read-only on the NAS and writes only to the local catalog,
so it does not need permission — but always **say in plain words which
month folder you are about to scan first**, then run exactly one chunk:

```bash
photo catalog scan-remote "/volume1/Family Photos/Unprocessed Photos" \
  --chunk 2003/2003-03 --host lewinarchives-jeanine --json \
  | python3 ~/.pi/agent/skills/jeanine-catalog/scripts/summarize.py scan -
```

Rules:

- **One `--chunk` per run.** Never scan the whole share root at once.
  For several months, run them one by one and report after each.
- **Already-scanned chunks are free:** re-running a finished chunk
  returns `up_to_date` almost instantly and adds nothing. Tell Jeanine
  "already in the master list" when that happens.
- After each chunk, report with the summarizer output, in this shape:
  *"I scanned March 2020: 903 items — 897 photos and 5 videos — 5.61 GB.
  Mostly JPGs, plus 22 Fuji RAW files. Nothing on the NAS was changed.
  The master list now knows about 1,069 items in 2 months."*
- End a multi-month job with a `months --sort bytes` summary so she
  sees the biggest months first.
- Local folders can be scanned the same way without `--host`:
  `photo catalog scan <path> --source-id <name> --json`.

## Hard safety rules (never break these)

- **Never write to the NAS.** No creates, moves, deletes, renames, or
  edits of originals — ever, in this skill. The scan commands above
  don't do any of that; do not add flags or commands that do. There is
  no delete/rename command in the catalog CLI — keep it that way.
- **Never scan as `jd` or any admin/writable account.** Always
  `--host lewinarchives-jeanine`.
- **Never scan a whole share root** (no `--chunk`): always name the
  month chunks explicitly, one run each.
- If a folder returns **Permission denied**: stop that chunk, say
  plainly *"I can't read that folder — the NAS permissions need fixing.
  I'll stop here so nothing gets half-done,"* and report it. Never fall
  back to another account.
- `#recycle` and other unreadable corners in a *successful pilot-mode
  scan* show up as named skips — that's fine; mention them only if the
  summarizer lists them.
- If the NAS is unreachable or a scan errors mid-run: say what you
  know, what you don't, and that re-running the same chunk is safe
  (finished chunks skip; unfinished ones resume).

## Failure handling

- `photo` command not found / old version: the repo or venv is out of
  date — say so plainly; do not improvise with system python.
- Catalog DB locked errors: another scan may be running — wait, retry
  once, then report.
- Numbers never match a `find` cross-check you were asked to run: stop
  and report both numbers exactly; do not pick one silently.
