#!/usr/bin/env python3
"""Move Steam Proton prefixes to one folder, named by game, and symlink them back.

  python3 steam-prefixes.py ~/Games/Prefixes           # preview only
  python3 steam-prefixes.py ~/Games/Prefixes --apply   # close Steam first
  python3 steam-prefixes.py ~/Games/Prefixes --install # run automatically from now on
  python3 steam-prefixes.py --uninstall                # stop running automatically
"""
import argparse, ctypes, http.client, shlex, errno, fcntl, hashlib, json, os, pwd, re, shutil, signal, stat, subprocess, sys, time
import urllib.request, uuid
from pathlib import Path

PARTIAL = ".steam-prefixes-partial"   # copy in progress, in the destination
OLD = ".steam-prefixes-old"           # original kept until the link is in place, in compatdata
LINK = ".steam-prefixes-link"         # link waiting to take the prefix's name, in compatdata
CHECK = ".steam-prefixes-check-me"    # leftover that differs from the moved prefix: never deleted
MARKER = ".steam-prefixes"            # shows the destination is really there (not an empty mount point)
SPARE = 1 << 30                       # leave at least 1 GiB free after a copy
STEAM_PROCS = {"steam", "steam.sh", "steamwebhelper"}

def real_home():
    """Home folder from the user database, so it is right even when HOME is unset or
    different (systemd and Steam set it, a shell may not). HOME is only the fallback."""
    try:
        h = pwd.getpwuid(os.getuid()).pw_dir
        if h and os.path.isabs(h):
            return Path(h)
    except (KeyError, OSError):
        pass
    return Path.home()


home = real_home()
state_dir = home / ".local/state"
cache_file = state_dir / "steam-prefixes.json"
lock_file = state_dir / "steam-prefixes.lock"
units = home / ".config/systemd/user"
installed = home / ".local/bin/steam-prefixes.py"


def say(*a):
    print(*a, flush=True)


def gone(p):
    return not os.path.lexists(p)


def real_dir(p):
    return os.path.isdir(p) and not os.path.islink(p)


# ---------- processes ----------

def own_procs():
    """Processes of this user, including non-dumpable ones (their /proc folder is root's)."""
    uid = str(os.getuid())
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit():
            try:
                for line in (proc / "status").read_text().splitlines():
                    if line.startswith("Uid:"):
                        if line.split()[1] == uid:
                            yield proc
                        break
            except (OSError, IndexError):
                pass


def steam_running():
    """Steam client (native, Flatpak or Snap) of this user. Assumes yes if it can't tell."""
    try:
        for proc in own_procs():
            try:
                if (proc / "comm").read_text().strip() in STEAM_PROCS:
                    return True
            except OSError:
                pass
        return False
    except OSError:
        return True


def in_use(prefix, appid):
    """True if a process of yours runs this game, uses this prefix, or has files open in it."""
    real = os.path.realpath(prefix)
    tail = f"/steamapps/compatdata/{appid}"
    # paths seen inside a Flatpak/container can differ from host paths, so also match by appid
    inside = lambda p: (p == real or p.startswith(real + "/")
                        or p.endswith(tail) or tail + "/" in p)
    ids = {f"{k}={appid}".encode() for k in ("SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID")}
    try:
        procs = list(own_procs())
    except OSError:
        return True
    for proc in procs:
        try:
            for var in (proc / "environ").read_bytes().split(b"\0"):
                key, _, value = var.partition(b"=")
                if var in ids or (key in (b"STEAM_COMPAT_DATA_PATH", b"WINEPREFIX") and value and (
                        inside(os.fsdecode(value)) or inside(os.path.realpath(os.fsdecode(value))))):
                    return True
        except OSError:  # gone, or non-dumpable (ssh-agent, gpg-agent): not a game
            continue
        paths = []
        for link in [proc / "cwd", proc / "root"]:
            try:
                paths.append(os.readlink(link))
            except OSError:
                pass
        try:
            for fd in (proc / "fd").iterdir():
                try:
                    paths.append(os.readlink(fd))
                except OSError:
                    pass  # closed meanwhile
            for line in (proc / "maps").read_text().splitlines():
                parts = line.split(maxsplit=5)
                if len(parts) == 6:
                    paths.append(parts[5])
        except OSError:
            pass
        if any(inside(p.removesuffix(" (deleted)")) for p in paths):
            return True
    return False


# ---------- files ----------

def manifest(top, from_disk=False):
    """Every entry under top: type, permissions, and link target or content hash.
    from_disk drops cached pages first (after os.sync), so a bad write to the drive shows."""
    def fail(e):
        raise e
    result = {}
    for folder, dirs, files in os.walk(top, onerror=fail):
        for name in dirs + files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            data = None
            if stat.S_ISLNK(mode):
                data, mode = os.readlink(path), stat.S_IFLNK
            elif stat.S_ISREG(mode):
                with open(path, "rb") as f:
                    if from_disk:
                        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    h = hashlib.sha256()
                    while chunk := f.read(1 << 20):
                        h.update(chunk)
                data = h.hexdigest()
            result[os.path.relpath(path, top)] = (mode, data)
    return result


def tree_size(top):
    total = 0
    for folder, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                raise OSError(f"{path} is a special file (pipe, socket or device); move this prefix by hand")
            total += max(st.st_size, 4096) if stat.S_ISREG(st.st_mode) else 4096
    return total


def rmtree(path):
    """Delete a real folder (never follows or deletes through a symlink), read-only parts too."""
    path = str(path)
    if not real_dir(path):
        raise OSError(f"refusing to delete {path}: not a real folder")
    os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | 0o700)
    for folder, dirs, _ in os.walk(path):
        for d in dirs:
            p = os.path.join(folder, d)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) | 0o700)
    shutil.rmtree(path)


_libc = None


def renameat2(a, b, flags):
    """Linux renameat2. Returns False if this system or filesystem doesn't support it."""
    global _libc
    try:
        if _libc is None:
            _libc = ctypes.CDLL(None, use_errno=True)
            _libc.renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                                        ctypes.c_char_p, ctypes.c_uint]
        f = _libc.renameat2
    except (OSError, AttributeError):
        return False
    if f(-100, os.fsencode(a), -100, os.fsencode(b), flags) == 0:
        return True
    e = ctypes.get_errno()
    if e in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        return False
    raise OSError(e, os.strerror(e), str(a), None, str(b))


def rename_noreplace(a, b):
    """Rename that never replaces something already at b (a plain rename silently
    replaces an empty folder)."""
    if not renameat2(a, b, 1):          # RENAME_NOREPLACE
        if os.path.lexists(b):
            raise FileExistsError(errno.EEXIST, "already exists", str(b))
        os.rename(a, b)


def write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unmounted(dest):
    """A mount point dest lives under that isn't mounted now, or None. Moving there would put
    the data on the wrong disk, hidden once the drive is mounted again."""
    points = []
    try:
        for line in Path("/etc/fstab").read_text(encoding="utf-8", errors="replace").splitlines():
            f = line.split()
            if len(f) >= 3 and not f[0].startswith("#") and f[1].startswith("/") and f[1] != "/" \
                    and f[2] not in ("swap", "none"):
                points.append(Path(f[1].replace("\\040", " ")))
    except OSError:
        pass
    for m in points:
        if (m == dest or m in dest.parents) and not os.path.ismount(m):
            return m
    # removable drives: something below /media/<user>, /run/media/<user> or /mnt must be mounted
    for base in (Path("/run/media"), Path("/media"), Path("/mnt")):
        if base in dest.parents:
            chain = [dest, *dest.parents]
            below = [a for a in chain if base in a.parents]
            if not any(os.path.ismount(a) for a in below):
                return below[-1]
    return None


def flatpak_can_see(dest):
    """Flatpak Steam only sees folders it was given; a link to anywhere else is dead inside it."""
    try:
        out = subprocess.run(["flatpak", "info", "--show-permissions", "com.valvesoftware.Steam"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    for line in out.splitlines():
        if not line.startswith("filesystems="):
            continue
        for e in line.split("=", 1)[1].split(";"):
            e = e.strip()
            if not e or e.startswith("!") or e.endswith(":ro"):
                continue
            e = re.sub(r":(rw|create)$", "", e)
            if e in ("host", "host-os") or (e == "home" and home in dest.parents):
                return True
            p = Path(str(home) + e[1:] if e.startswith("~") else e)
            if p.is_absolute() and (p == dest or p in dest.parents):
                return True
    return False


def stop(msg):
    """Expected while a drive is unplugged: say so, without marking the timer's unit failed."""
    say(msg)
    sys.exit(1 if sys.stdout.isatty() else 0)


# ---------- remembered state ----------

def load_state(apply):
    """Remembered names, failed lookups, the marker id and unfinished moves."""
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        say(f"{cache_file} is unreadable; starting with an empty one")
        if apply:  # keep the broken file for inspection instead of overwriting it
            try:
                os.replace(cache_file, cache_file.with_name(cache_file.name + ".bad"))
            except OSError:
                pass
        data = {}
    if not isinstance(data, dict):
        data = {}
    st = {k: data[k] if isinstance(data.get(k), dict) else {}
          for k in ("names", "missed", "failed", "journal")}
    st["marker"] = data["marker"] if isinstance(data.get("marker"), str) else ""
    return st


def save_state(st):
    write_atomic(cache_file, json.dumps(st, indent=1, ensure_ascii=False))


# ---------- moving ----------

def move(prefix, target, appid, st, steam_open=False):
    """Move and link. The original is deleted only after a verified copy is safely on disk
    and linked. Each step is recorded first, so an interrupted run is finished next time."""
    key = str(prefix)
    old = prefix.with_name(prefix.name + OLD)
    if os.path.lexists(old) and not old.is_symlink():
        raise OSError(f"{old} is left over from an earlier run; check it first")

    if os.lstat(prefix).st_dev == os.stat(target.parent).st_dev:
        # Same drive: rename, no file data rewritten.
        tmp = prefix.with_name(prefix.name + LINK)
        if tmp.is_symlink():
            tmp.unlink()
        tmp.symlink_to(target, target_is_directory=True)
        st["journal"][key] = {"target": str(target), "mode": "rename"}
        save_state(st)
        try:
            rename_noreplace(prefix, target)
        except OSError as e:
            tmp.unlink()
            del st["journal"][key]
            save_state(st)
            if e.errno != errno.EXDEV:  # EXDEV: another mount of the same drive; copy instead
                raise
        else:
            os.rename(tmp, prefix)
            os.sync()
            del st["journal"][key]
            save_state(st)
            return

    # Another drive: copy, verify, link, then delete the original.
    need = tree_size(prefix) + SPARE
    free = shutil.disk_usage(target.parent).free
    if need > free:
        raise OSError(f"not enough free space in {target.parent} "
                      f"(needs {need >> 20} MiB, has {free >> 20} MiB)")
    partial = target.with_name(target.name + PARTIAL)
    if os.path.lexists(partial):
        raise OSError(f"{partial} already exists")
    try:
        shutil.copytree(prefix, partial, symlinks=True)
        # reread both sides, so a file changed during the copy is caught too
        os.sync()  # the copy must be on disk, not just in memory, before the original goes
        verified = manifest(prefix)
        if verified != manifest(partial, from_disk=True):
            raise OSError("the copy does not match the original")
        if (steam_running() and not steam_open) or in_use(prefix, appid):
            raise OSError("Steam or the game started during the copy")
        ino = os.lstat(prefix)
        st["journal"][key] = {"target": str(target), "mode": "copy", "ino": [ino.st_dev, ino.st_ino]}
        save_state(st)
        try:
            rename_noreplace(partial, target)
        except OSError:
            del st["journal"][key]
            save_state(st)
            raise
    finally:
        if real_dir(partial):
            rmtree(partial)

    if old.is_symlink():
        old.unlink()
    old.symlink_to(target, target_is_directory=True)
    # Swap link and folder in one step where the filesystem allows it.
    if not renameat2(old, prefix, 2):   # RENAME_EXCHANGE
        old.unlink()
        os.rename(prefix, old)
        try:
            prefix.symlink_to(target, target_is_directory=True)
        except OSError:
            os.rename(old, prefix)
            raise
    os.sync()
    # Something may have written to the original after it was checked: delete it only if
    # everything in it is also in the copy.
    if subset(manifest(old), verified):
        rmtree(old)
    else:
        keep = prefix.with_name(prefix.name + CHECK)
        say(f"  NOTE: {prefix} changed after it was copied; the original is kept as {keep.name}")
        flag()
        if gone(keep):
            os.rename(old, keep)
    del st["journal"][key]
    save_state(st)


def subset(small, big):
    return all(big.get(k) == v for k, v in small.items())


problems = []


def flag():
    """Something needs the user's attention: the run exits non-zero so the unit shows failed."""
    problems.append(1)


def recover(st, apply, steam):
    """Finish or undo moves a previous run didn't complete. Returns prefixes to leave alone."""
    hold = set()
    for key, j in list(st["journal"].items()):
        prefix, target = Path(key), Path(j.get("target", ""))
        old = prefix.with_name(prefix.name + OLD)
        tmp = prefix.with_name(prefix.name + LINK)
        act = "" if apply else "would "
        if prefix.is_symlink():
            say(f"interrupted move of {prefix}: link is in place, {act}finish")
        elif gone(prefix) and real_dir(old):
            say(f"interrupted move of {prefix}: {act}put the original back")
            if apply:
                os.rename(old, prefix)
        elif gone(prefix) and real_dir(target):
            say(f"interrupted move of {prefix}: data is in {target}, {act}link it")
            if apply:
                if tmp.is_symlink():
                    os.rename(tmp, prefix)
                else:
                    prefix.symlink_to(target, target_is_directory=True)
        elif gone(prefix):
            say(f"WARNING: interrupted move of {prefix}: neither it nor {target} is there. "
                "Check by hand; the note about it is kept.")
            flag()
            hold.add(key)
            continue
        if real_dir(prefix) and os.path.lexists(target):
            ino = os.lstat(prefix)
            same = j.get("ino") == [ino.st_dev, ino.st_ino]
            if j.get("mode") == "copy" and real_dir(target) and same:
                # the original is still here, so target is only an unfinished copy of it
                if steam or not apply:
                    say(f"interrupted copy {target}: {act}delete it (original is still in {prefix})")
                    hold.add(key)
                    continue
                if subset(manifest(target), manifest(prefix)):
                    say(f"deleting unfinished copy {target} (original is still in {prefix})")
                    rmtree(target)
                else:
                    keep = target.with_name(target.name + CHECK)
                    say(f"NOTE: {target} differs from {prefix}; kept as {keep.name}. Check it by hand.")
                    flag()
                    os.rename(target, keep) if gone(keep) else None
            else:
                say(f"WARNING: both {prefix} and {target} exist after an interrupted move. "
                    "Check which one has your data; neither is touched until then.")
                flag()
                hold.add(key)
                continue
        if not apply:
            hold.add(key)
            continue
        for p in (tmp, old):
            if p.is_symlink():
                p.unlink()
        del st["journal"][key]
        save_state(st)
    return hold


def leftovers(libs, dest, apply):
    """Clean up after runs of this or older versions that stopped part way."""
    act = "" if apply else "would "
    for lib in libs:
        compat = lib / "steamapps/compatdata"
        for p in sorted(compat.glob("*")):
            n = p.name
            if n.endswith(LINK) and p.is_symlink():
                base = p.with_name(n[:-len(LINK)])
                if gone(base) and real_dir(os.path.realpath(p)):
                    say(f"{act}put leftover link {p} in place as {base}")
                    if apply:
                        os.rename(p, base)
                else:
                    say(f"{act}remove leftover link {p}")
                    if apply:
                        p.unlink()
            if n.endswith(CHECK):
                flag()
                say(f"NOTE: {p} is an old copy of a moved prefix that differs from the moved "
                    "one. Compare and delete it yourself if it's not needed.")
            m = re.fullmatch(r"(\d+)(\.steam-prefixes-old|\.old)", n)
            if not m:
                continue
            prefix = p.with_name(m[1])
            if p.is_symlink():
                if m[2] == OLD:
                    if apply:
                        p.unlink()
                continue
            if not p.is_dir():
                continue
            rp, rl = os.path.realpath(p), os.path.realpath(prefix)
            if rl == rp or rl.startswith(rp + "/"):
                say(f"NOTE: {prefix} points into {p}; leaving both alone")
                flag()
                continue
            if prefix.is_symlink() and prefix.is_dir():
                if not apply:
                    say(f"would compare leftover {p} with {prefix.resolve()}")
                    continue
                old_m, new_m = manifest(p), manifest(prefix.resolve())
                if all(new_m.get(k) == v for k, v in old_m.items()):
                    say(f"removing leftover {p}: everything in it is in {prefix.resolve()}")
                    rmtree(p)
                else:
                    keep = p.with_name(m[1] + CHECK)
                    say(f"NOTE: leftover {p} differs from {prefix.resolve()}; kept as {keep.name}")
                    flag()
                    if gone(keep):
                        os.rename(p, keep)
            elif gone(prefix):
                say(f"{act}put leftover {p} back as {prefix}")
                if apply:
                    os.rename(p, prefix)
            else:
                say(f"NOTE: {p} and {prefix} both exist; check {p} by hand")
                flag()
    if dest.is_dir():
        for p in sorted(dest.glob("*" + PARTIAL)):
            if real_dir(p):  # never the only copy: originals stay until after the copy is renamed
                say(f"{act}remove unfinished copy {p}")
                if apply:
                    rmtree(p)


# ---------- names ----------

def vdf_text(s):
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), s)


def vdf_value(text, key):
    m = re.search(rf'"{key}"\s+"((?:[^"\\]|\\.)*)"', text, re.I)
    return vdf_text(m[1]) if m else None


def binary_vdf(data):
    """Parse Steam's binary VDF (shortcuts.vdf) into nested dicts."""
    pos = 0

    def cstr():
        nonlocal pos
        end = data.index(b"\0", pos)
        s = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        return s

    def node():
        nonlocal pos
        out = {}
        while True:
            t = data[pos]
            pos += 1
            if t == 8:
                return out
            k = cstr()
            if t == 0:
                out[k] = node()
            elif t == 1:
                out[k] = cstr()
            elif t in (2, 3, 4, 6):
                out[k] = int.from_bytes(data[pos:pos + 4], "little")
                pos += 4
            elif t in (7, 10):
                out[k] = int.from_bytes(data[pos:pos + 8], "little")
                pos += 8
            else:
                raise ValueError(f"unknown type {t}")

    try:
        return node()
    except (IndexError, ValueError) as e:
        raise ValueError(f"unreadable binary VDF: {e}")


def shortcut_names(path):
    data = path.read_bytes()
    found = {}
    try:
        top = binary_vdf(data)
        for group in top.values():
            if isinstance(group, dict):
                for entry in group.values():
                    if isinstance(entry, dict):
                        e = {k.lower(): v for k, v in entry.items()}
                        if isinstance(e.get("appid"), int) and isinstance(e.get("appname"), str):
                            found[str(e["appid"])] = e["appname"]
    except ValueError:
        for m in re.finditer(rb"\x02appid\x00(.{4})\x01appname\x00([^\x00]*)\x00", data, re.I | re.S):
            found[str(int.from_bytes(m[1], "little"))] = m[2].decode(errors="replace")
    return found


def log_launches(roots):
    """appid -> exe path, from the launch lines in Steam's logs."""
    found = {}
    line = re.compile(r"AppId=(\d+) -- .*?proton['\"]? waitforexitandrun +(['\"])(.+?\.exe)\2", re.I)
    for root in roots:
        logs = []
        for log in (root / "logs").glob("*.txt"):
            try:
                logs.append((log.stat().st_mtime, log))
            except OSError:
                pass
        for _, log in sorted(logs):
            try:
                with log.open(encoding="utf-8", errors="replace") as f:
                    for text in f:
                        if m := line.search(text):
                            found[m[1]] = m[3]
            except OSError:
                pass
    return found


def name_from_path(exe):
    m = (re.search(r"/steamapps/common/([^/]+)/", exe)
         or re.search(r"/Games/(?:Hydra|Heroic)/([^/]+)/", exe))
    return m[1] if m else Path(exe).stem


def store_name(appid):
    """Name from the Steam store, or None if it has none. Raises OSError when offline."""
    url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"
    with urllib.request.urlopen(url, timeout=10) as reply:
        try:
            data = json.load(reply)[appid]
            return data["data"]["name"] if data["success"] else None
        except (ValueError, KeyError, TypeError):
            return None


def folder_name(name, appid):
    s = re.sub(r'[/\\:]+', " ", name)  # "AC/DC" -> "AC DC", not "ACDC"
    s = re.sub(r'[\x00-\x1f\x7f*?"<>|™®©]+', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    while len(s.encode()) > 200:
        s = s[:-1]
    return s.strip(" .") or appid


# ---------- install ----------

def systemctl(*a):
    try:
        return subprocess.run(["systemctl", "--user", *a]).returncode == 0
    except FileNotFoundError:
        sys.exit("systemctl not found; automatic runs need systemd.")


def unit_quote(s):
    s = str(s)
    if any(c in s for c in "\n\r"):
        sys.exit(f"Can't use a path with a line break in it: {s!r}")
    return '"' + (s.replace("\\", "\\\\").replace('"', '\\"')
                  .replace("%", "%%").replace("$", "$$")) + '"'


def install(dest):
    # A stable path for the timer: /usr/bin/python3, else python3 on PATH (on NixOS a
    # profile link such as /run/current-system/sw/bin/python3), else this interpreter.
    python = ("/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK)
              else shutil.which("python3") or sys.executable)
    if Path(__file__).resolve() != installed.resolve():
        installed.parent.mkdir(parents=True, exist_ok=True)
        tmp = installed.with_name(f".{installed.name}.tmp")
        shutil.copyfile(__file__, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, installed)  # a run starting meanwhile sees the old or new file, never half
    write_atomic(units / "steam-prefixes.service",
                 "[Unit]\nDescription=Name and link Steam prefixes\n\n[Service]\nType=oneshot\n"
                 f"ExecStart={unit_quote(python)} {unit_quote(installed)} {unit_quote(dest)} --apply\n"
                 "TimeoutStartSec=6h\nNice=10\nIOSchedulingClass=idle\n")
    write_atomic(units / "steam-prefixes.timer",
                 "[Unit]\nDescription=Run steam-prefixes regularly\n\n[Timer]\n"
                 "OnStartupSec=30\nOnCalendar=minutely\n\n[Install]\nWantedBy=timers.target\n")
    if not (systemctl("daemon-reload") and systemctl("enable", "--now", "steam-prefixes.timer")):
        sys.exit("systemctl failed; see the message above.")
    say("Installed. It now runs every minute and moves new prefixes while Steam is closed.")


def uninstall():
    """Stop automatic runs. A copy that is running finishes its current step safely."""
    if shutil.which("systemctl"):
        systemctl("disable", "--now", "steam-prefixes.timer")
        systemctl("stop", "steam-prefixes.service")
    for f in (units / "steam-prefixes.timer", units / "steam-prefixes.service"):
        f.unlink(missing_ok=True)
    try:  # only remove the installed copy if it is this script, not a file of yours
        if installed.read_text(encoding="utf-8", errors="replace").startswith(
                '#!/usr/bin/env python3\n"""Move Steam Proton prefixes'):
            installed.unlink()
    except OSError:
        pass
    if shutil.which("systemctl"):
        systemctl("daemon-reload")
        systemctl("reset-failed", "steam-prefixes.service")
    say("Automatic runs removed. Your prefixes and links are unchanged.")


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("dest", nargs="?")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--new-marker", action="store_true", help=argparse.SUPPRESS)
    # for callers such as a Steam plugin: move while Steam is open (the per-prefix in-use
    # checks still apply), limit to some appids, and get a RESULT line to parse
    ap.add_argument("--steam-open", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--only", action="append", default=[], metavar="APPID", help=argparse.SUPPRESS)
    ap.add_argument("--skip", action="append", default=[], metavar="APPID", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if any(not a.isdigit() for a in args.only + args.skip):
        ap.error("--only and --skip take a numeric appid")
    report = bool(args.only or args.skip or args.steam_open)
    if os.geteuid() == 0:
        sys.exit("Run this as your normal user, not with sudo.")
    if args.uninstall:
        return uninstall()
    if not args.dest:
        sys.exit(__doc__)
    apply = args.apply
    dest = Path(args.dest).expanduser().resolve()
    # a kill (logout, shutdown, systemctl stop) unwinds normally, so cleanup code runs
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    roots = {p.resolve() for p in (
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".config/Steam",
        home / ".config/Steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
        home / "snap/steam/common/.local/share/Steam",
    ) if (p / "steamapps").is_dir()}

    libs = set(roots)
    flatpak_root = (home / ".var/app/com.valvesoftware.Steam/.local/share/Steam").resolve()
    flatpak_libs = {flatpak_root} & roots
    for root in roots:
        try:
            text = (root / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'"path"\s+"((?:[^"\\]|\\.)*)"', text, re.I):
            p = Path(vdf_text(m[1]))
            if (p / "steamapps").is_dir():
                libs.add(p.resolve())
                if root == flatpak_root:
                    flatpak_libs.add(p.resolve())

    bad = dest in (Path("/"), home) or any(
        dest == lib / "steamapps" or lib / "steamapps" in dest.parents for lib in libs)
    if bad:
        sys.exit(f"{dest} can't be the destination; pick a folder of its own, like ~/Games/Prefixes")
    if args.install:
        return install(dest)

    names = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                text = acf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            i, n = vdf_value(text, "appid"), vdf_value(text, "name")
            if i and i.isdigit() and n:
                names[i] = n

    # non-Steam games added to Steam
    for root in roots:
        for f in root.glob("userdata/*/config/shortcuts.vdf"):
            try:
                names.update(shortcut_names(f))
            except OSError:
                pass

    # One run at a time: the timer fires every minute and a big copy takes longer.
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not apply:
            fcntl.flock(lock, fcntl.LOCK_UN)
    except BlockingIOError:
        if apply:
            say("Another run is still working. Nothing changed.")
            if report:
                say("RESULT busy moved=0 skipped=0 errors=0")
            return
        say("Note: an automatic run is working right now, so this preview may be out of date.")

    st = load_state(apply)
    steam = steam_running()

    # The marker holds an id that is also remembered here, so an empty mount point
    # (drive not mounted) can't pass for the real destination.
    marker = dest / MARKER
    def find_links():
        return [p for lib in libs for p in (lib / "steamapps/compatdata").glob("*")
                if p.name.isdigit() and p.is_symlink() and dest in Path(os.readlink(p)).parents]

    links = find_links()
    alive = any(p.exists() for p in links)

    def marker_ok():
        try:
            return bool(st["marker"]) and marker.read_text(encoding="utf-8", errors="replace").strip() == st["marker"]
        except OSError:
            return False

    def set_marker():
        st["marker"] = uuid.uuid4().hex
        write_atomic(marker, st["marker"] + "\n")
        save_state(st)

    if (m := unmounted(dest)):
        stop(f"{m} is not mounted, so {dest} isn't really there. Nothing changed.")
    if (links or st["marker"]) and not args.new_marker:
        if not dest.is_dir():
            stop(f"{dest} is missing (drive not mounted?). Nothing changed.")
        if not alive and not marker_ok():
            stop(f"Can't confirm {dest} is available (drive not mounted?). Nothing changed.\n"
                     f"If {dest} is mounted and correct, run once with --apply --new-marker.")
    if apply and (args.new_marker or (alive and not marker_ok())):
        dest.mkdir(parents=True, exist_ok=True)
        set_marker()

    hold = recover(st, apply, steam)

    for link in find_links():
        if args.new_marker and not link.exists():
            say(f"dead link {link} kept this time (new marker); the next run removes it")
        elif not link.exists():
            say(f"{'' if apply else 'would '}remove dead link {link}")
            if apply:
                link.unlink(missing_ok=True)

    if apply and steam and not args.steam_open:
        if st["journal"] or sys.stdout.isatty():
            say("Steam is running, so nothing was moved.")
        return

    leftovers(libs, dest, apply)

    # Names for prefixes Steam no longer has details for.
    remembered = st["names"]
    remembered.update(names)  # so a game keeps its name after it is uninstalled
    launches = None
    lookups = 0
    now = time.time()
    for lib in libs:
        for prefix in (lib / "steamapps/compatdata").glob("*"):
            appid = prefix.name
            if (not appid.isdigit() or appid == "0" or appid in names
                    or prefix.is_symlink() or not prefix.is_dir()):
                continue
            if appid in remembered:
                names[appid] = remembered[appid]
                continue
            if launches is None:
                launches = log_launches(roots)
            name = None
            # IDs from 2**31 up are non-Steam shortcuts, which the store can't know
            if (int(appid) < 2**31 and lookups < 5 and now - st["missed"].get(appid, 0) > 86400
                    and now - st["failed"].get(appid, 0) > 3600):
                lookups += 1  # at most 5 per run, so an unreachable store can't stall it
                try:
                    name = store_name(appid)
                    if not name:
                        st["missed"][appid] = now
                except (OSError, http.client.HTTPException, ValueError):
                    st["failed"][appid] = now  # offline or refused: try again in an hour
                    say(f"store lookup failed for {appid} (offline?)")
            if not name and appid in launches:
                name = name_from_path(launches[appid])
            if name:
                names[appid] = remembered[appid] = name
    if apply:
        save_state(st)

    # If one appid has prefixes in two libraries, the one in the library where the game is
    # installed gets the plain name.
    todo = sorted((not (lib / f"steamapps/appmanifest_{p.name}.acf").exists(), str(p), lib, p)
                  for lib in libs for p in (lib / "steamapps/compatdata").glob("*")
                  if p.name.isdigit() and p.name != "0" and real_dir(p) and str(p) not in hold)
    found = 0
    taken = set()
    flatpak_ok = None
    skipped = errors = 0
    for _, _, lib, prefix in todo:
        if (args.only and prefix.name not in args.only) or prefix.name in args.skip:
            continue
        if True:
            appid = prefix.name
            if appid not in names:
                say(f"skip {prefix} (no name found)")
                continue
            clean = folder_name(names[appid], appid)
            for target in (dest / clean, dest / f"{clean} [{appid}]"):
                if target.name.casefold() not in taken and not os.path.lexists(target) \
                        and not os.path.lexists(target.with_name(target.name + PARTIAL)):
                    break
            else:
                say(f"skip {prefix} ({target} already exists)")
                continue
            taken.add(target.name.casefold())
            if lib in flatpak_libs:
                if flatpak_ok is None:
                    flatpak_ok = flatpak_can_see(dest)
                if not flatpak_ok:
                    say(f"skip {prefix}: Flatpak Steam can't see {dest}. Allow it with\n"
                        f"  flatpak override --user --filesystem={shlex.quote(str(dest))} com.valvesoftware.Steam")
                    continue
            say(f"{prefix} -> {target}")
            if not apply:
                found += 1
                continue
            if (steam_running() and not args.steam_open) or in_use(prefix, appid):
                say("  skipped: Steam or the game is running")
                skipped += 1
                continue
            try:
                dest.mkdir(parents=True, exist_ok=True)
                if not marker_ok():
                    set_marker()
                move(prefix, target, appid, st, args.steam_open)
                found += 1
            except (OSError, ValueError) as e:
                say(f"  not moved: {e}")
                errors += 1

    if found or not apply:
        say(f"{found} prefix(es) " + ("moved." if apply else "to move. Add --apply to do it."))
    if report or skipped or errors:
        say(f"RESULT {'needs-check' if problems else 'done'} moved={found if apply else 0} "
            f"skipped={skipped} errors={errors}")
    if problems:
        sys.exit("Something above needs a look (lines starting with WARNING or NOTE).")


if __name__ == "__main__":
    main()
