# GSD-345: dedupe reclaim — deletion manifests and a gated delete

Source issue: GSD-345. Builds on the GSD-315 hash pass and the GSD-295 keeper
rule. Nothing in this slice deletes anything: it builds the per folder-month
delete list, the dry run, the owner approval stamp, and the gated delete
command. The first dry runs are for the top three folder-months: 2014-03,
2009-09, 2013-09.

Code: `src/domestic_soul_sniper/reclaim.py`. CLI: `photo reclaim`.
Tests: `tests/test_reclaim.py`.

## Commands

```bash
cd ~/Projects/domestic-soul-sniper
source .venv/bin/activate

# 1. build the delete list for one folder-month (copies only, keeper kept)
photo reclaim manifest --source "Unprocessed Photos" \
  --folder 2014/2014-03 --month 2014-03

# 2. dry run: count, exact bytes, catalog agreement (deletes nothing)
photo reclaim dry-run \
  --manifest ~/.local/share/domestic-soul-sniper/reclaim-manifests/2014-03-unprocessed-photos-2014-2014-03.json \
  --db ~/.local/share/domestic-soul-sniper/catalog.db

# 3. owner review gate
photo reclaim approve --manifest <manifest.json> --approver JD --note "reviewed"

# 4. gated delete on the NAS
photo reclaim delete --manifest <manifest.json> \
  --confirm DELETE --expected-files 10084 --expected-bytes 74940000000
```

`--folder` can be left off when only one folder carries that month label; it
is required when two folders share a label (2014-03 can exist in more than one
folder) so a list never merges two folders' copies.

## What the manifest holds

- `scope`: source, folder, folder-month label.
- `entries`: one record per extra copy — source, relative path, filename,
  folder, folder-month, size in bytes, sha256, and the group's keeper.
- `totals` and `report_totals`: copy count and bytes. They must be equal or
  `manifest` refuses to write the list. Keepers never appear in `entries`.
- `list_sha256`: hash over the scope and every listed copy. Approval binds to
  this hash.
- `approval`: null until a person runs `photo reclaim approve`. The approval
  carries an HMAC signature over the approver, time, list hash, count and
  bytes, keyed by a private key file kept outside the manifest folder
  (`~/.local/share/domestic-soul-sniper/reclaim-approval.key`, mode 600, or
  `--key-file`). A hand-edited approval block has no valid signature and the
  delete refuses it.

## Gates on `photo reclaim delete`

All checked before a single file is removed:

1. Owner approval is present, its `list_sha256` matches the manifest's, and
   its signature verifies against the approval key. A forged or unsigned
   approval is refused.
2. `--confirm DELETE` was passed.
3. `--expected-files` / `--expected-bytes`, when given, still match.
4. `--min-age-hours`, when given, has passed since approval.
5. The catalog still agrees: every listed path is still a non-keeper copy with
   the same sha256 and size, and no group keeper is on the list.

Then only the listed paths are unlinked under the share root, each one after
its on-disk size is checked against the catalog size. Over SSH the NAS-side
deleter is shipped inline (stdlib only) and refuses absolute paths, `..`, and
anything that resolves outside the share root. `--root` points at a local
stand-in folder for offline rehearsal and tests only.

## Open owner calls (not decided here)

- Whether the keeper rule stands for deletion as written (it is applied here
  as the report uses it: session reference, earliest year, shortest path,
  alphabetical).
- The cooling-off time between an approval and a delete for copies nobody has
  reviewed. `--min-age-hours` enforces a wait only when a person passes it.
- A write-capable NAS account for the delete (pass `--host` with that alias).
- Approval to rebuild the NAS shards so replica sync can run.

## What happens after a delete

The delete records a `*.result.json` file next to the manifest with counts,
exact bytes freed, the approval, and per-path outcomes. Catalog row updates
and shard pushes belong to the reclaim pass's own step; this command does not
change catalog rows.

## Owner-mark mode (GSD-346 integration)

The culling view lets the owner hand-queue copies (`dupe_action='delete'`,
with explicit keeps). To turn *that* queue into a manifest instead of the
auto keeper report:

```bash
photo reclaim manifest --from-marks [--source SHARE] [--month YYYY-MM]
```

- Entries are exactly the owner-marked copies; the set's displayed keeper is
  the owner's `keep`-marked copy when present, else the classic-rule survivor.
- Sets where **every** copy is queued are quarantined into `blocked_sets` —
  they never enter the list until the owner un-queues one copy.
- `dry-run`, `approve` (signed) and `delete` work unchanged. The delete-time
  catalog re-check is marks-aware: every listed row must *still* be queued
  and every set must *still* have an un-queued survivor, or the run refuses.
- A successful delete prunes the removed rows from the catalog (recorded in
  the result ledger as `catalog_rows_deleted`), so the manifest is void after
  its own run — a second attempt refuses with "catalog disagrees" instead of
  silently reporting missing files.
