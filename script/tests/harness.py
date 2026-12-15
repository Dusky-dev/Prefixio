"""Test harness: runs as root, builds fake Steam trees for user 'tester', runs the script as tester."""
import hashlib, json, os, pwd, shutil, subprocess, sys, time, random, signal
from pathlib import Path

SRC = Path(sys.argv[1])
SCRIPT = Path("/opt/sp/steam-prefixes.py")
T = Path(__file__).parent
U = pwd.getpwnam("tester")
H = Path(U.pw_dir)
STEAM = H / ".local/share/Steam"
COMPAT = STEAM / "steamapps/compatdata"
DEST = H / "Games/Prefixes"
IMG = T / "drive.img"
results = []


def sh(*a, check=True):
    return subprocess.run(a, check=check, capture_output=True, text=True)


def run(*args, env=None, timeout=300):
    e = {"HOME": str(H), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    e.update(env or {})
    p = subprocess.run(["runuser", "-u", "tester", "--", "/usr/bin/env", *[f"{k}={v}" for k, v in e.items()],
                        "python3", str(SCRIPT), *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"\n   {info}"))


def chown(p):
    sh("chown", "-R", "tester:tester", str(p))


def umount_all():
    for _ in range(5):
        r = subprocess.run(["umount", str(H / "Games")], capture_output=True)
        if r.returncode:
            break


def reset(cross=False, size="2G"):
    umount_all()
    shutil.rmtree(H / ".local", ignore_errors=True)
    shutil.rmtree(H / "Games", ignore_errors=True)
    shutil.rmtree(H / ".steam", ignore_errors=True)
    shutil.rmtree(H / ".var", ignore_errors=True)
    COMPAT.mkdir(parents=True)
    (STEAM / "userdata/123/config").mkdir(parents=True)
    (STEAM / "logs").mkdir(parents=True)
    (STEAM / "steamapps/libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n\t"0"\n\t{{\n\t\t"path"\t\t"{STEAM}"\n\t}}\n}}\n')
    (H / "Games").mkdir()
    if cross:
        IMG.unlink(missing_ok=True)
        sh("truncate", "-s", size, str(IMG))
        sh("mkfs.ext4", "-q", "-F", str(IMG))
        sh("mount", "-o", "loop", str(IMG), str(H / "Games"))
    chown(H)


def acf(appid, name):
    (STEAM / f"steamapps/appmanifest_{appid}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"universe"\t\t"1"\n\t"name"\t\t"{name}"\n'
        f'\t"UserConfig"\n\t{{\n\t\t"name"\t\t"wrong"\n\t}}\n}}\n')


def shortcuts(entries):
    """entries: list of (appid, name, exe). Binary VDF the way Steam writes it."""
    b = b"\x00shortcuts\x00"
    for i, (aid, name, exe) in enumerate(entries):
        b += b"\x00" + str(i).encode() + b"\x00"
        b += b"\x02appid\x00" + aid.to_bytes(4, "little")
        b += b"\x01AppName\x00" + name.encode() + b"\x00"
        b += b"\x01Exe\x00" + exe.encode() + b"\x00"
        b += b"\x02IsHidden\x00" + (0).to_bytes(4, "little")
        b += b"\x00tags\x00\x08"
        b += b"\x08"
    b += b"\x08\x08"
    (STEAM / "userdata/123/config/shortcuts.vdf").write_bytes(b)


def prefix(appid, files=20, size=1000, seed=0):
    p = COMPAT / str(appid)
    rnd = random.Random(seed or int(appid) % 100000)
    (p / "pfx/drive_c/users/steamuser/Saves").mkdir(parents=True)
    (p / "pfx/dosdevices").mkdir(parents=True)
    os.symlink("../drive_c", p / "pfx/dosdevices/c:")
    for i in range(files):
        (p / f"pfx/drive_c/users/steamuser/Saves/save{i}.dat").write_bytes(rnd.randbytes(size))
    (p / "version").write_text("GE-Proton\n")
    ro = p / "pfx/readonly"
    ro.mkdir()
    (ro / "f").write_text("x")
    os.chmod(ro / "f", 0o444)
    os.chmod(ro, 0o555)
    chown(p)
    return p


def digest(p):
    """Content of a prefix, wherever it really is."""
    p = Path(os.path.realpath(p))
    out = {}
    for folder, dirs, files in os.walk(p):
        for n in dirs + files:
            f = os.path.join(folder, n)
            if os.path.islink(f):
                out[os.path.relpath(f, p)] = "L" + os.readlink(f)
            elif os.path.isfile(f):
                out[os.path.relpath(f, p)] = hashlib.sha256(open(f, "rb").read()).hexdigest()
            else:
                out[os.path.relpath(f, p)] = "D"
    return out


def state():
    f = H / ".local/state/steam-prefixes.json"
    return json.loads(f.read_text()) if f.exists() else {}


def install_script():
    SCRIPT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SRC, SCRIPT)
    os.chmod(SCRIPT, 0o755)


def fake_proc(name, env=None, cwd=None):
    d = Path("/opt/sp/bin")
    d.mkdir(parents=True, exist_ok=True)
    exe = d / name
    shutil.copy("/bin/sleep", exe)
    e = {"PATH": "/usr/bin:/bin"}
    e.update(env or {})
    return subprocess.Popen(["runuser", "-u", "tester", "--", "/usr/bin/env", "-i",
                             *[f"{k}={v}" for k, v in e.items()], str(exe), "300"], cwd=cwd)


def kill(p):
    subprocess.run(["pkill", "-u", "tester", "-f", "/opt/sp/bin/"])
    p.wait()
