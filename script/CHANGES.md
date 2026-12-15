# steam-prefixes.py: hardening changes (15 Dec 2026)

Decisions from the handoff are kept: data lives in ~/Games/Prefixes/<Name>, compatdata/<id> is a link,
cross-drive = copy + SHA-256 verify, same drive = rename, timer every minute, moves only while Steam is closed,
unnamed prefixes and compatdata/0 are never touched.

## Data safety
- Lock file (~/.local/state/steam-prefixes.lock): a manual run and the timer never overlap.
- Every move is written to a journal first; the next run finishes or undoes an interrupted move.
- Link swap is atomic (renameat2 EXCHANGE) where the filesystem supports it; renames never replace an existing folder.
- os.sync() before the original is deleted, and the copy is verified from disk, not from memory cache.
- Original is re-checked after the swap; if anything wrote to it after the copy was verified, it is kept as
  <id>.steam-prefixes-check-me instead of deleted.
- Leftovers from interrupted runs (.old, -old, -link, -partial) are cleaned only when provably redundant;
  anything that differs is kept and flagged.
- Free-space check (needs prefix size + 1 GiB) before a cross-drive copy.
- Prefixes with pipes/sockets/devices are refused (they could hang a copy).
- Unmounted-drive guard: marker now holds a random id remembered in the state file, so an empty mount
  point can't pass; dest under an fstab mount point or /media, /run/media, /mnt must actually be mounted.
- Same-drive rename that fails with EXDEV (bind mounts) falls back to copy.

## Detection
- Steam detection reads /proc (no pgrep needed): steam, steam.sh, steamwebhelper, own user only, Flatpak/Snap included.
- In-use check also matches SteamAppId/SteamGameId/STEAM_COMPAT_APP_ID and sandbox path forms; per-fd races handled.
- Flatpak Steam: refuses to move unless Flatpak Steam is allowed to see the destination; prints the override command.

## Names, state, parsing
- Proper binary VDF parser for shortcuts.vdf (regex kept as fallback); escaped quotes in .acf/.vdf handled.
- State file written atomically; a corrupt one is kept as .bad.
- Store lookups: max 5 per run, failures retried after 1 hour (was every minute).
- Folder names: "AC/DC" -> "AC DC", control chars removed, length capped; preview no longer shows two prefixes
  going to the same folder; if an appid has prefixes in two libraries, the installed one gets the plain name.

## systemd
- ExecStart uses /usr/bin/python3 and full systemd escaping (spaces, quotes, %, $, backslash).
- Timer: OnCalendar=minutely; service runs at low CPU/IO priority, 6 h timeout (a kill cleans up safely).
- Script and units are written atomically; --uninstall stops a running service and only deletes the installed
  copy if it is this script. Refuses to run under sudo. Unknown options are rejected.
- Runs that need your attention (WARNING/NOTE lines) exit 1, so `systemctl --user status steam-prefixes` shows failed.

## Plugin flags (for the Millennium plugin)
--steam-open (move while Steam is open; per-prefix in-use checks still apply), --skip APPID, --only APPID,
final line `RESULT <done|needs-check|busy> moved=N skipped=N errors=N`.
