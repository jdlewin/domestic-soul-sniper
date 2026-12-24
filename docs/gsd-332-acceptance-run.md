# GSD-332: skateboard acceptance run (X-E3 card -> sessionize -> cull -> grade -> export -> NAS/Plex -> first purge)

Status: runbook and check script ready on branch `agent/gsd-332` (2026-12-23).
The run itself has not been executed yet. Nothing here deletes anything until
step 7's recorded owner gate.

This page is the whole run: the exact commands, and the numbers that prove each
step. The check script prints the numbers and a pass or fail per stage, so the
evidence in each comment is a real command output, not a summary.

## Owner decisions (locked 2026-12-23)

- Test shoot: the shoot on the camera now (X-E3 RAF only for this demo).
- Machine: `b1kbrd` (jd's Linux box). The web UI on port 8000 is the test surface.
- Flow A: sessionize first (card split into named shoots), then cull inside each
  session. Library-first culling is not the supported happy path.
- Export bar: every kept frame gets mono (Acros) + color, print + web. A partial
  variant is a fail.
- Deletion: included. The first real purge is part of acceptance (step 7 gate).

## The bar, in one table

| Stage | Passes when |
|---|---|
| 1 import + sessionize | each session is `copied`, local RAF count = card count for its range, checksums recorded, NAS raw tree verified |
| 2 cull | proofs for every frame, zero undecided frames, selects count = kept |
| 3 grade | color stock set; graded/mono = kept and graded/color = kept |
| 4 meta | meta applied, originals byte-identical to their import checksums |
| 5 export | print mono/color and web mono/color all = kept; total files = kept x 4; strip log present; web files really resized |
| 6 distribution | push to NAS with no errors/conflicts; every finished file and decision marker in the sync manifest; snapshot taken |
| 7 purge | gate clear, owner-reviewed dry run, manifest exists, rejects gone, keepers intact |

## The check script

```text
photo acceptance <session> [<session> ...] [--stage N|a,b|all] [--card PATH] [--now UNIX] [--json]
```

- Give it every session the run created; it checks each one, then totals them.
- `--stage` limits the run to one step (or a list). Default is all seven.
- `--card` adds the card check to stage 1: RAFs on the card vs RAWs in the
  sessions. It is not run for stages other than 1.
- Exit code 0 = every requested check passed; 1 = at least one failed (or the
  stage value was rejected). `--json` prints the same report as data.
- `info` lines are facts for the comment, not failures (for example the dry-run
  manifest numbers are in the output; the clean state is all `PASS`).

It reads the same code the pipeline uses (`status`, `purge`, `session`), so a
pass means the session is actually complete. It writes, deletes, and syncs
nothing.

## Step 0: prep (before the card goes in)

```bash
cd ~/domestic-soul-sniper && git pull --ff-only && git log --oneline -1
lsblk -o NAME,LABEL,SIZE,MOUNTPOINT
find /run/media/$USER -iname '*.RAF' | wc -l     # card RAF count: write it down
```

Restart the web server on the new code and check it answers:

```bash
pkill -f 'domestic_soul_sniper.cli web'; sleep 1
nohup .venv/bin/python -m domestic_soul_sniper.cli web --port 8000 > ~/photo-web.log 2>&1 &
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/     # want 200
```

Restore the newest NAS catalog snapshot and check the row count:

```bash
photo catalog snapshot --pull
photo catalog status          # files: 358268 (schema v5), as posted by Whistler
```

Record the prep result in a comment (master hash, HTTP code, snapshot id, row
count). The card stays out until prep is green.

Known gate before grading: PR 32 (Velvia / Pro Neg Hi recipes) is still open.
Either it merges, or jd records a go for the on-master looks
(`pro-neg-hi` / `astia`) in a comment on GSD-332 before step 3. No silent
substitution. The hash loop for GSD-315 is paused for the demo window.

## Step 1: insert + sessionize

Plug the card in. The udev watcher opens
`http://127.0.0.1:8000/sessionize?path=<mount>` (the same page is under the
`sessionize` link in the web UI). Frames are listed in capture order with
previews and the time-gap split proposals.

Read-only look at the same data from the shell:

```bash
photo sessionize-frames <mount> --json | head -40      # frames, gaps, proposals
```

jd names the ranges on the page and confirms. That runs
`sessionize.create_sessions` in `copied` mode: one session folder per range,
RAFs copied in, NAS backup run, marks seeded.

Then prove it:

```bash
photo acceptance <session> --stage 1 --card <mount>
photo status <session> --json         # stages.imported, counts.raw, raw_backup
```

Pass lines expected per session: `local copies`, `copied mode`,
`sha256 checksums`, `NAS raw tree verified` (session.yaml `raw_backup.verified`
with the canonical NAS path), and the card line `card RAFs=N session RAWs=N PASS`
across all sessions together.

## Step 2: cull inside each session

In the web UI open the session, pick a frame, mark keep (`k`) or reject (`x`).
Proofs come from `proof/neutral`; a cache miss is re-pulled from the NAS and a
missing preview shows a placeholder and is logged. Work until the session
shows zero undecided frames.

```bash
photo proof <session>                  # only if proofs are missing
photo acceptance <session> --stage 2
photo status <session> --json          # counts.selects, counts.rejects, hygiene.frames
```

Pass: `proofs for every frame`, `no undecided frames`, `selects match kept`.
Owner reads the kept and rejected numbers out loud; they go in the comment.

## Step 3: grade mono Acros + the chosen color stock

```bash
photo grade <session>                  # acros mono + session.color_stock color
# only if jd picks a different color look at the gate:
photo grade <session> --color-stock velvia     # or pro-neg-hi / astia
photo acceptance <session> --stage 3
```

jd spot-checks a tune preview on the page (the tune overlay is mono only).
Pass: `color stock set`, `graded mono` = kept, `graded color` = kept.

## Step 4: meta

```bash
photo meta <session> --keyword <word> [--keyword ...] [--gps LAT,LON]
photo meta <session> --time-shift +1h        # only if the camera clock was wrong
photo acceptance <session> --stage 4
```

Capture dates come from the card EXIF; if the clock was off, correct with
`--correct-dt` at import or the GSD-301 strip, then confirm against the card.
Pass: `meta applied`, `originals untouched` (every local RAW hashed against its
import checksum, 0 changed). The `capture dates` line is information for the
comment.

## Step 5: export print + web for both variants

```bash
photo export <session>                 # sensitive-data stripping on by default
photo acceptance <session> --stage 5
ls <session>/export/print/mono | wc -l ; ls <session>/export/print/color | wc -l
ls <session>/export/web/mono  | wc -l ; ls <session>/export/web/color  | wc -l
```

Pass: four `export <pack> <variant>` lines each equal to kept,
`four files per kept frame` = kept x 4, `sensitive data stripped` (strip log
present), `web exports really resized`. Open one file per variant and pack from
the web UI or the desktop to spot-check.

## Step 6: verify distribution

```bash
photo sync <session> --push            # finished work + decision files
photo acceptance <session> --stage 6
```

Pass: `pushed to the NAS` (direction push, no errors, no conflicts),
`finished files in sync manifest` (all of them), `decision files in sync
manifest` (selects + rejects markers). `catalog snapshot` is an information line:
take the snapshot on the NAS after the marks (`photo catalog snapshot --push`)
so the Mac and Linux catalogs converge, and post the counts from
`photo catalog status`. Plex: confirm the finished files show up on the NAS
library (owner device check is fine). Kept RAWs stay in their own tree outside
the Plex folders (GSD-304).

## Step 7: first real purge (owner gate)

Parked until the cooling-off window ends (owner decision 2026-12-23): the
109 rejects in `2026-10-31-676-fuji` (221 files, 5.55 GB) cool off between
2027-01-04 and 2027-01-08. Steps 1-6 are done for the test frame. On
2027-01-04 the dry run is re-checked against those exact counts and posted
here; nothing is deleted until the owner says yes.

Nothing is deleted before the gate is recorded. Read the dry run first:

```bash
photo purge <session> --dry-run        # paths, count, bytes, waiting rejects, eligible-at
photo hygiene <session> --json         # cooling_off_days + source, rejects_waiting
```

Pin the reviewed counts so a changed list refuses to run:

```bash
photo purge <session> --dry-run --expected-images 109 --expected-files 221
# exit 1 with "purge images/files changed ... review the dry run again"
# means the list moved: post it and go back to the owner.
```

Cooling off blocks the test-shoot rejects (default 30 days). jd picks one, in a
comment on GSD-332, before anything runs:

- waive or shorten for the test shoot, or
- scope this deletion to already-cooled-off backlog rejects.

To shorten this one shoot after that decision is written:

```bash
photo hygiene <session> --cooling-off-days 0
photo purge <session> --dry-run        # confirm the list matches what jd approved
```

Then the real run, with the reviewed counts so a changed list is refused:

```bash
photo purge <session> --confirm PURGE --expected-images 109 --expected-files 221
photo acceptance <session> --stage 7
```

Pass: `gate clear`, `purge executed` (manifest in `logs/purge-manifest-*.json`,
files/images/bytes_freed, 0 errors), `rejects gone`, `keepers intact` (kept RAWs
and all four exports still there). Log the GB freed from the manifest
(`bytes_freed`). The NAS copy is never deleted by `photo purge`; its paths are
listed under `nas.targets` in the manifest for a deliberate deletion sync.

## Step 8: retro

Larry posts one comment with: per-step evidence (counts, screenshots at cull,
grade, export, NAS and Plex verification), wall-clock time, every failure or gap
hit filed as a follow-up issue and linked, and a clear pass or fail verdict
against the bars above. Partial completion is a fail with specifics.

## Full-run check at the end

```bash
photo acceptance <session1> <session2> ... --card <mount>
```

`RESULT: PASS` means every stage passed on every session. That output, plus the
screenshots and the Plex check, is the retro evidence.

## Non-goals

HEIC/CR2/NEF sources (X-E3 demo only), library-first culling, ML culling,
mobile ingestion, deleting anything before the recorded step 7 gate.
