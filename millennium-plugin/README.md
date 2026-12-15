# Steam Prefixes (Millennium plugin)

Moves new Proton prefixes into `~/Games/Prefixes/<Game Name>` while Steam is open,
using the same `steam-prefixes.py` the systemd timer uses. The plugin has no copy of
the moving logic: its Lua backend runs the script with `--apply --steam-open`.

## When it runs
- 1 minute after Steam starts
- 2 minutes after a game exits (gives Steam Cloud time to upload saves)
- every 15 minutes
- only while no game is running; if one is, it waits and checks again every 2 minutes
- "Preview" and "Move" buttons, plus the prefix folder setting, in Millennium settings > Plugins > Steam Prefixes

The script's own checks still apply to every prefix: it is skipped if any process uses
it, the copy is verified before the original is deleted, and a lock stops the plugin
and the timer from running at the same time.

## Install
1. Install the hardened script first, from `../script/` (this also refreshes the timer):
   `python3 steam-prefixes.py ~/Games/Prefixes --install`
   It must end up at `~/.local/bin/steam-prefixes.py` (or set another path in the plugin's settings).
2. Unpack the plugin folder from the release zip:
   `mkdir -p ~/.local/share/millennium/plugins && unzip steam-prefixes.zip -d ~/.local/share/millennium/plugins/`
   This gives `~/.local/share/millennium/plugins/steam-prefixes/`.
3. Restart Steam, open Millennium settings > Plugins, enable "Steam Prefixes", and let Steam reload.
4. Open the plugin's page and press Preview. The output appears under "Last run".
   It is also saved in `~/.local/state/steam-prefixes-plugin.log`.

Keep the systemd timer. The plugin only works while Steam is open and the timer only
moves while Steam is closed, so together they cover both.

## Changing the prefix folder
Open the plugin's page, type a folder or press Browse, then Save. Saving runs
`steam-prefixes.py <folder> --install`, so the systemd timer switches to the same folder.
The folder is stored only in the timer's service file, and the plugin reads it from there,
so the two can't drift apart. If the script refuses the folder (for example one inside
`steamapps`), nothing changes and the page shows why. Prefixes already moved stay in the old
folder and keep working; only new ones go to the new folder.

## Remove
Disable it in Millennium settings, or delete the `~/.local/share/millennium/plugins/steam-prefixes` folder.
Prefixes and links are left as they are.

## Build from source
`bun install && bun run build`. The frontend is written to `.millennium/Dist/index.js`; the plugin folder is
`plugin.json`, `backend/` and `.millennium/Dist/`.
