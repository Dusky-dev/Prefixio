# Prefixio

Prefixio moves Steam's Proton prefixes out of `steamapps/compatdata/<appid>` into one
folder named by game, such as `~/Games/Prefixes/Elden Ring`, and leaves a symlink behind
so Steam and Proton keep working as before. Your Wine prefixes (and the saves inside them)
end up somewhere you can find, back up and browse by name instead of by number.

It has two parts that share one engine:

| Part | Folder | What it does |
|---|---|---|
| Script | [`script/`](script/) | `steam-prefixes.py`, a single Python file. Run it by hand, or install a systemd user timer that runs it every minute while Steam is closed. |
| Millennium plugin | [`millennium-plugin/`](millennium-plugin/) | A plugin for the [Millennium](https://steambrew.app) Steam client mod. It runs the installed script while Steam is open (after a game exits and at Steam start) and adds a settings page for the destination folder. |

The plugin has no moving logic of its own. Both parts call the same script, and a lock
keeps them from ever running at the same time.

Linux only. Native, Flatpak and Snap Steam are supported.

## How it works

1. Find every Proton prefix in every Steam library (`compatdata/<appid>`).
2. Name it from the game's `appmanifest_*.acf`, from `shortcuts.vdf` for non-Steam games,
   or from a Steam store lookup. Prefixes it can't name are left alone, and so is `compatdata/0`.
3. Move it to `<dest>/<Game Name>`: a rename on the same drive, or a copy plus SHA-256 verify
   across drives.
4. Put a symlink at `compatdata/<appid>` pointing to the new folder.

Without `--apply` it only shows what it would do.

## Data safety

Prefixes can hold save games, so the rule is that no run may lose data, even if it is killed
halfway, the drive fills up or the destination drive isn't mounted.

- **Lock.** A lock file means a manual run, the timer and the plugin never overlap.
- **Journal.** Every move is written down before it starts. The next run finishes or undoes
  a move that was interrupted.
- **Copy and verify across drives.** The copy is checked by SHA-256, read back from disk
  after `sync`, before the original is removed. If anything wrote to the original after the
  copy was verified, the original is kept as `<appid>.steam-prefixes-check-me` instead of deleted.
- **Atomic link swap.** Uses `renameat2` exchange where the filesystem supports it, and renames
  never replace an existing folder.
- **Unmounted-drive guard.** The destination holds a marker file with a random id that the
  script remembers, so an empty mount point is never mistaken for the real drive.
- **In-use check.** A prefix is skipped if any of your processes runs that game or has files
  open inside it. By default nothing moves while Steam is open at all.
- **Free space check** before a cross-drive copy (prefix size plus 1 GiB).
- **Leftovers** from interrupted runs are deleted only when they are provably identical to the
  moved prefix. Anything that differs is kept and flagged.
- **Runs that need your attention exit 1**, so `systemctl --user status steam-prefixes`
  shows them as failed.

The full list is in [`script/CHANGES.md`](script/CHANGES.md).

## Install the script

Needs Python 3.9 or newer and nothing else. Automatic runs need systemd.

```sh
# preview: shows what would move, changes nothing
python3 script/steam-prefixes.py ~/Games/Prefixes

# move now (close Steam first)
python3 script/steam-prefixes.py ~/Games/Prefixes --apply

# run automatically from now on
python3 script/steam-prefixes.py ~/Games/Prefixes --install
```

`--install` copies the script to `~/.local/bin/steam-prefixes.py` and installs
`steam-prefixes.service` and `steam-prefixes.timer` under `~/.config/systemd/user/`.
The timer runs every minute and only moves prefixes while Steam is closed.

Check on it with:

```sh
systemctl --user status steam-prefixes
journalctl --user -u steam-prefixes
```

To stop automatic runs: `python3 ~/.local/bin/steam-prefixes.py --uninstall`.
Moved prefixes and their links stay where they are and keep working.

Run it as your normal user, never with `sudo`.

If you use Flatpak Steam, Flatpak must be allowed to see the destination folder. The script
refuses to move anything until it is, and prints the `flatpak override` command to fix it.

## Install the Millennium plugin

1. Install the script with `--install` first, as above. The plugin runs
   `~/.local/bin/steam-prefixes.py` in your real home folder (taken from the user database, so a
   moved or symlinked `~/.steam` doesn't matter).

   Current Steam runs its client, and so the plugin, inside its own container (Steam Runtime 3,
   pressure-vessel), which has no `python3` and sets `HOME` to `~/.config/steam`. So the plugin runs
   the script on your system, through the launcher Steam itself uses to start games
   (`steam-runtime-launch-client --alongside-steam`). There it uses the first Python 3.9+ in
   `/usr/bin`, `/usr/local/bin`, the NixOS profiles, `PATH` or your login shell's `PATH`. If none is
   found, the settings page says so. The page's Diagnostics button shows what the plugin sees.
2. Download `steam-prefixes.zip` from the [latest release](https://github.com/Dusky-dev/Prefixio/releases/latest)
   (or build it, see below) and unpack it into Millennium's plugin folder. Plugins are plain folders there:
   ```sh
   mkdir -p ~/.local/share/millennium/plugins
   unzip steam-prefixes.zip -d ~/.local/share/millennium/plugins/
   ```
   You should end up with `~/.local/share/millennium/plugins/steam-prefixes/plugin.json`.
3. Restart Steam, open Millennium settings > Plugins, enable "Steam Prefixes", and let Steam reload.
4. Open the plugin's page and press Preview.

Keep the systemd timer. The plugin works while Steam is open and the timer while it is closed,
so together they cover both. The plugin's log is at `~/.local/state/steam-prefixes-plugin.log`.

More detail, including how the destination folder setting works, is in
[`millennium-plugin/README.md`](millennium-plugin/README.md).

### Build the plugin

Needs [Bun](https://bun.sh). The build uses Millennium's `millennium-ttc` compiler.

```sh
cd millennium-plugin
bun install
bun run build
```

This writes the frontend to `millennium-plugin/.millennium/Dist/index.js`. To install a build
straight from the source folder, copy or link the whole `millennium-plugin` folder to
`~/.local/share/millennium/plugins/steam-prefixes`.

### Releases

GitHub Actions builds the plugin on every push and pull request. To publish a release,
set `version` in `millennium-plugin/plugin.json`, merge that to `main`, then either push a
matching tag:

```sh
git tag v1.0.4
git push origin v1.0.4
```

or create a release on GitHub (Releases > Draft a new release) with a new tag such as `v1.0.4`
on `main`. Either way the workflow checks that the tag matches the plugin version, then
attaches `steam-prefixes.zip` (the plugin folder) and `steam-prefixes.py` to the release,
creating it if it doesn't exist yet.

## Tests

`script/tests/` builds fake Steam libraries for a throwaway user and runs the script against
them, including cross-drive moves on an ext4 loop image, interrupted moves, unmounted drives
and prefixes in use. It must run as root in a disposable machine or container, because it
creates a user named `tester`, mounts a loop device and writes to `/opt/sp`:

```sh
sudo useradd -m tester
sudo python3 script/tests/tests.py script/steam-prefixes.py        # all tests
sudo python3 script/tests/tests.py script/steam-prefixes.py t1 t3  # some tests
```

Don't run it on your gaming machine.

## Not tested on real Steam yet

Everything so far has been tested against fake Steam trees, not a real Steam install:

- The hardened script passes its sandbox tests but hasn't run against a real Steam library,
  real Proton games or a real Flatpak or Snap Steam.
- The Millennium plugin builds, but hasn't been loaded in a real Steam client. It targets the
  64-bit Millennium on Linux with a Lua backend and no native code, so nothing in it is tied to
  32-bit or 64-bit. Its hooks (game exit, Steam start, the settings page) and the way the
  frontend passes arguments to the Lua backend haven't been seen working yet.
- Steam Cloud behaviour after a move (the plugin waits two minutes after a game exits before moving)
  is an assumption, not something observed.

Back up anything you care about before the first `--apply`, and check the preview first.

## License

[MIT](LICENSE)
