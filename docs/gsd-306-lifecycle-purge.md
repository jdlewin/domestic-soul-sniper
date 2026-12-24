# GSD-306: lifecycle purge v2 — cooling-off period and split local/NAS deletion

Status: built on branch `agent/gsd-306`. No real NAS deletes; synthetic
sessions only in the tests.

## What was built

1. **Config and per-shoot cooling-off.**
   - Config key `cooling_off_days` (default 30; negative values clamp to 0,
     junk falls back to 30). The default is a number for the human to confirm —
     change it in `~/.config/domestic-soul-sniper/config.yaml`.
   - Per-shoot override: session field `cooling_off_days` in `session.yaml`,
     set with `photo hygiene <session> --cooling-off-days N` or cleared with
     `--clear-cooling-off-days`. Junk values in a hand-edited session file
     (text, list, bool) are ignored at load and fall back to config.
   - Reject time = reject marker file mtime (`rejects/`). A missing or zero
     time blocks that frame with reason `missing reject time`. The latest
     matching marker wins, so re-rejecting restarts the clock.

2. **Two separate operations.**
   - Local cache eviction stays `backup.evict_local_raws` / `photo evict`
     (GSD-311): local `raw/` only, after a verified NAS backup. Never touches
     the NAS copy.
   - Rejected-master purge: `purge.purge_rejected_masters` / `photo purge`.
     - Gate: cooling-off elapsed AND every kept frame has its print + web
       exports in every variant folder (mono + color on dual-variant sessions)
       AND the session is not `referenced`.
     - Dry run: `photo purge <session> --dry-run` (`purge.purge_plan`) lists
       every file with relative path, kind, stem, bytes and sha256, plus
       waiting rejects (with their eligible-at time) and session-level
       blockers. Deletes nothing.
     - Real run: needs `confirm="PURGE"` and, when passed, matching
       `--expected-images` / `--expected-files` counts. Hashes are
       re-checked immediately before deleting; a changed or vanished file
       stops the run.
     - Manifest: `logs/purge-manifest-<epoch>.json` — one entry per deleted
       file (`path`, `relative`, `kind`, `stem`, `bytes`, `sha256`),
       `bytes_freed`, `images`, `files`, `errors`, `created_at`, and the `nas`
       block (`performed: false`, `targets: [...]`, note). One summary line is
       appended to `logs/purge.log` (`nas_deleted=0`).
     - `session.yaml` checksums/counts/stages are refreshed; reject markers
       stay as the decision record.

3. **NAS propagation stays deliberate.** `photo purge` never deletes on the
   NAS. The manifest lists `nas.targets` (the NAS RAW paths for the purged
   frames) for a deliberate deletion sync to consume; `nas.performed` is
   always `false`. No real NAS delete until a human confirms the first run.

4. **status --json / hygiene block.** `status.build_status(session)` now
   includes `hygiene`:
   - `frames`: total / kept / rejected / undecided
   - `undecided`: count + local RAW bytes
   - `purge_eligible`: count + bytes + image stems
   - `rejects_waiting`: count + bytes + per-image reason and eligible_at
   - `kept_raws`: count + local RAW bytes
   - `cooling_off_days`, `cooling_off_source` (`session` | `config`)
   - `keepers_exported`, `missing_exports`, `blocked`
   - `kept_raw_placement`: `<kept_raw_root>/YYYY/<session-dir>/`

   `photo hygiene <session> [--json]` prints the same block.

5. **Kept-RAW placement.** GSD-304 approved keeping RAWs in their own tree
   outside the Plex photo folders. `purge.kept_raw_placement` names it:
   `<kept_raw_root>/YYYY/<session-dir>/`; config `kept_raw_root` defaults to
   `/volume1/Photo Archive/domestic-soul-sniper/kept-raws` (the epic control
   folder).

Frame universe is local RAWs plus proofs, so a session whose local `raw/` was
evicted still reports frames and still purges rejected leftover derivatives
(the NAS target for the already-evicted RAW is named in the manifest rather
than deleted).

## Safety notes

- NAS originals under `Unprocessed Photos` and `Photo Archive` are never
  touched. Nothing in this change writes to the NAS at all.
- `referenced` sessions are refused by purge (their frames are the originals
  in place).
- The web UI's delete-rejected button goes through the same purge gates:
  `/api/rejected` previews the purge plan (eligible vs still in cooling-off)
  and `/api/delete-rejected` calls `purge_rejected_masters`. A fresh reject
  cannot be deleted from the web. `purge.delete_rejected` is also gated.
- The `session.yaml` loader no longer raises on junk
  `cooling_off_days` (previously crashed every status call).

## Tests

`tests/test_lifecycle_purge.py` — 13 tests on synthetic sessions with a local
folder standing in for the NAS:

- cooling-off gate (fresh reject blocked, 31-day-old eligible), per-shoot
  override both ways, missing reject time blocks that frame
- keeper-export gate (missing print export blocks; dual-variant needs both
  variant exports)
- referenced session refused, originals untouched
- dry-run accuracy (every file with sha256/bytes, nothing deleted) and the
  confirmed run deleting exactly that set; stale `--expected-images` /
  `--expected-files` counts refused; confirmation word required
- deletion manifest contents (entries, sha256, bytes_freed, timestamp,
  confirm, nas block) and `logs/purge.log`
- local evict never touches the NAS; purge never touches the NAS; purge after
  eviction clears rejected derivatives only and names the NAS RAW target
- `status --json` hygiene counts/bytes and kept-RAW placement
- config `cooling_off_days` default/round-trip/clamping
- CLI wiring: `photo hygiene` (override set/clear), `photo purge` dry run,
  refused without confirmation, confirmed run with manifest
- web delete goes through the purge gates (fresh reject not eligible, keeper
  export gate blocks, aged reject purges and writes the manifest)
- junk session `cooling_off_days` ignored without crashing status

Run: `.venv/bin/python -m pytest -q` → 242 passed (240 before the two review fixes).
