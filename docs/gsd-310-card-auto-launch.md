# GSD-310 — Card auto-launch: OS watcher opens the pre-scanned sessionizer

## What it does

Plug in a camera card, and the sessionizer page opens on the card that was
just mounted, with the ordered frames and time-gap split proposals already
computed by the GSD-299 backend (shown by the GSD-300 page). The human only
confirms the boundaries and names. Nothing is copied or imported until that
confirm step.

The watcher is strictly read-only on the card. Its only writes are the small
state file and logs under `~/.local/share/domestic-soul-sniper/cards/`.

## Command

```text
photo watch-cards <mount> [--port N] [--state-dir DIR] [--no-open] [--json]
photo watch-cards --watch [--root DIR]... [--port N] [--poll-seconds S]
                        [--max-polls N] [--no-open] [--json]
```

`watch-cards <mount>` handles one mount event (what udev calls on Linux).
`watch-cards --watch` polls mount roots — `/Volumes` on macOS,
`/run/media/<user>` and `/media/<user>` on Linux — and calls the same handler
for newly visible volumes.

### Detection and dedupe

- A volume is a card when a read-only name walk finds at least one still
  image file (RAF/CR2/NEF/JPG, any letter case). Empty volumes, phones with
  only HEIC files, and other non-image mounts return `noop` with no message
  and no state entry.
- The launch key is `volume UUID + mount path`. On macOS the UUID comes
  straight from DiskArbitration (`DAVolumeUUID`) through ctypes: `diskutil
  info` took 10-20+ seconds on a freshly attached disk image, while the
  DiskArbitration call is under 10 ms. Linux uses `findmnt`/`blkid`, with a
  device-number fallback (`dev:<st_dev>`) for fake folders and odd
  filesystems.
- Active keys live in `~/.local/share/domestic-soul-sniper/cards/watched.json`.
  Repeat events while the card stays mounted return `duplicate` and do
  nothing. When the mount goes away its key is pruned; reinserting the same
  card launches again.
- `--watch` baselines volumes already present when it starts, so existing
  drives do not launch at login. An internal macOS disk (`DADeviceInternal`)
  is skipped. A freshly appearing mount that is briefly empty is retried for
  up to 3 polls before going quiet, which avoids a race where the mount
  folder exists a moment before its files.

### Server and browser

- `server_is_up(port)` probes `/sessionize` on `127.0.0.1:<port>` and checks
  it is the photo web UI page.
- If nothing is answering, the watcher starts
  `python -m domestic_soul_sniper.cli web --port <port>` detached, logging to
  `cards/web.log`, and waits up to 5 seconds.
- It opens `http://127.0.0.1:<port>/sessionize?path=<mount>` with `open` on
  macOS or `xdg-open` on Linux. If the browser cannot open (or `--no-open`
  was passed), the result carries one line with the exact command and URL,
  e.g. `open 'http://127.0.0.1:8000/sessionize?path=...'`, or
  `photo web --port 8000 & open 'http://...'` if the server is down too.

## OS glue

All files are under `deploy/watch-cards/`:

- `macos/com.domestic-soul-sniper.watch-cards.plist.template` — user
  LaunchAgent running `photo watch-cards --watch --port <port>`, `RunAtLoad`,
  `KeepAlive`, logs under the cards state folder.
- `macos/install.sh` / `macos/uninstall.sh` — fill the template with the
  repo venv `photo` path (or `PHOTO_BIN`), bootstrap/bootout the agent in
  `gui/<uid>`. Override port with `PHOTO_PORT`; default 8000.
- `linux/99-domestic-soul-sniper-cards.rules` — udev rule on block filesystem
  add events calls `/usr/local/lib/domestic-soul-sniper/watch-cards-udev %k`.
- `linux/watch-cards-udev.sh` — waits for the mount with `findmnt`, finds the
  desktop user (`/run/media/<user>`, `/media/<user>`, mount owner, or first
  login session), then runs `photo watch-cards <mount>` as that user via a
  transient `systemd-run` unit or a detached `su` fallback.
- `linux/install.sh` / `linux/uninstall.sh` — install the script with the
  photo path baked in plus the rule, reload udev; remove both again.

## Tests

`tests/test_watch_cards.py` covers:

- card with RAFs launches once and the opened URL serves the GSD-300 page;
  the backend payload from that server has both frames and one gap proposal
  (`split_index` 1, 540 minutes, `auto_split` false);
- second event for the same mount is `duplicate`;
- after unmount + prune, inserting the same folder launches again;
- empty/HEIC-only and missing paths are quiet no-ops with no state file;
- server down gets started (real in-process server) and serves the page;
- browser failure prints a single-line command with port and URL;
- polling loop launches once across polls, ignores baselines, and retries a
  mount whose files appear a poll after the folder;
- card tree is byte-identical before and after;
- CLI `watch-cards` prints the URL/command without a browser and is quiet on
  duplicate.

## Real-setup proof (macOS, 2026-12-19)

Ran the watcher loop on this Mac with a mounted HFS+ disk image
(`GSD310CHEWIE`, 16 MB) holding two fake RAFs in `DCIM/100FUJI` with capture
times 09:00 and 18:00 (540 minutes apart). The volume UUID came from
DiskArbitration (`3C5E552F-7005-30D8-BD88-2A57A2C2736B`).

Result: the newly mounted volume produced one launch event, started
`photo web` on a fresh port, and the API behind the opened URL returned
`count=2`, `proposed=[alpha 0-0, bravo 1-1]`, `proposals=[split_index 1,
gap_minutes 540.0]`, `gap_minutes=90.0`. Attaching a second empty HFS+ image
(`GSD310EMPTYCH`) produced no event and no state entry. The state file held
only `<volume UUID>:/Volumes/GSD310CHEWIE`. Both images were detached
afterwards.

Linux: the udev rule and helper script are shipped and pass `sh -n`. They
were NOT exercised on Linux hardware during this build — the Linux box may
be asleep. The same `photo watch-cards` command and polling loop are covered
by the cross-platform tests.
