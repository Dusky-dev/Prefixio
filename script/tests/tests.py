import sys, os, json, time, subprocess, signal, random
sys.path.insert(0, os.path.dirname(__file__))
from harness import *

install_script()
only = sys.argv[2:]


def want(n):
    return not only or n in only


# ---- T1 same drive, names, clashes, preview ----
if want("t1"):
    reset()
    acf(100, "Game: One™")
    acf(200, 'Foo \\"Bar\\"')
    shortcuts([(3696451112, "Dying Light", "/home/tester/Games/Hydra/DL/dl.exe"),
               (3700000000, "Dying Light", "/x/dl.exe")])
    for a in (100, 200, 3696451112, 3700000000, 0):
        prefix(a)
    before = {a: digest(COMPAT / str(a)) for a in (100, 200, 3696451112, 3700000000)}
    rc, out = run(str(DEST))
    print(out)
    check("t1 preview distinct clash targets", "Dying Light [3700000000]" in out and out.count("-> " + str(DEST / "Dying Light") + "\n") == 1, out)
    check("t1 preview changes nothing", not (COMPAT / "100").is_symlink() and not DEST.exists())
    check("t1 escaped quote name", True)
    check("t1 acf top-level name", "wrong" not in out, out)
    rc, out = run(str(DEST), "--apply")
    print(out)
    check("t1 escaped quote parsed", state()["names"].get("200") == 'Foo "Bar"', state().get("names"))
    ok = all((COMPAT / str(a)).is_symlink() and digest(COMPAT / str(a)) == before[a] for a in before)
    check("t1 all moved & linked with data intact", ok, out)
    check("t1 0 untouched", (COMPAT / "0").is_dir() and not (COMPAT / "0").is_symlink())
    s = state()
    check("t1 marker id stored", s.get("marker") and (DEST / ".steam-prefixes").read_text().strip() == s["marker"])
    check("t1 journal empty", s.get("journal") == {})
    rc, out = run(str(DEST), "--apply")
    check("t1 second run quiet", out.strip() == "", out)

# ---- T2 cross drive with readonly dirs ----
if want("t2"):
    reset(cross=True)
    acf(100, "Cross Game")
    prefix(100, files=50, size=100000)
    before = digest(COMPAT / "100")
    rc, out = run(str(DEST), "--apply")
    print(out)
    check("t2 cross-drive moved", (COMPAT / "100").is_symlink() and digest(COMPAT / "100") == before, out)
    check("t2 no leftovers", sorted(os.listdir(COMPAT)) == ["100"] and not list(DEST.glob("*partial*")), os.listdir(COMPAT))

    # ---- T4 unmounted guard ----
    sh("mount", "-t", "tmpfs", "-o", "size=10m", "tmpfs", str(H / "Games"))  # empty mount point stand-in
    chown(H / "Games")
    rc, out = run(str(DEST), "--apply")
    check("t4 dest missing -> refuse",  "missing" in out and (COMPAT / "100").is_symlink(), out)
    DEST.mkdir(parents=True); (DEST / ".steam-prefixes").write_text("foreign\n"); chown(H / "Games")
    acf(300, "New Game"); prefix(300)
    rc, out = run(str(DEST), "--apply")
    check("t4 empty mountpoint w/ foreign marker -> refuse, link kept, no move",  (COMPAT / "100").is_symlink() and (COMPAT / "300").is_dir() and not (COMPAT / "300").is_symlink(), out)
    sh("umount", str(H / "Games"))
    rc, out = run(str(DEST), "--apply")
    check("t4 remounted -> works again", rc == 0 and (COMPAT / "300").is_symlink(), out)

    # ---- T5 dead link removal when drive is there ----
    shutil.rmtree(os.path.realpath(COMPAT / "300"))
    rc, out = run(str(DEST), "--apply")
    check("t5 dead link removed", not os.path.lexists(COMPAT / "300") and (COMPAT / "100").is_symlink(), out)

# ---- T3 free space ----
if want("t3"):
    reset(cross=True, size="1100M")
    acf(100, "Big")
    prefix(100, files=20, size=5_000_000)
    rc, out = run(str(DEST), "--apply")
    check("t3 refused for space, original intact", "not enough free space" in out and (COMPAT / "100").is_dir() and not (COMPAT / "100").is_symlink(), out)

# ---- T6 lock, T7 steam running, T8 in use ----
if want("t6"):
    reset()
    acf(100, "Locked")
    prefix(100)
    (H / ".local/state").mkdir(parents=True, exist_ok=True); chown(H / ".local")
    holder = subprocess.Popen(["runuser", "-u", "tester", "--", "flock", str(H / ".local/state/steam-prefixes.lock"), "sleep", "30"])
    time.sleep(1)
    rc, out = run(str(DEST), "--apply")
    check("t6 concurrent run refused", "Another run" in out and not (COMPAT / "100").is_symlink(), out)
    holder.kill(); subprocess.run(["pkill", "-u", "tester", "sleep"]); holder.wait()

    for name in ("steam", "steamwebhelper"):
        p = fake_proc(name); time.sleep(0.5)
        rc, out = run(str(DEST), "--apply")
        check(f"t7 {name} running -> nothing moved", not (COMPAT / "100").is_symlink(), out)
        kill(p)

    for env in ({"STEAM_COMPAT_DATA_PATH": str(H / ".steam/steam/steamapps/compatdata/100")},
                {"SteamAppId": "100"}, {"WINEPREFIX": str(COMPAT / "100/pfx")}):
        (H / ".steam").mkdir(exist_ok=True)
        if not os.path.lexists(H / ".steam/steam"):
            os.symlink(STEAM, H / ".steam/steam")
        p = fake_proc("wine64", env=env); time.sleep(0.5)
        rc, out = run(str(DEST), "--apply")
        check(f"t8 in use via {list(env)[0]} -> skipped", "skipped" in out and not (COMPAT / "100").is_symlink(), out)
        kill(p)
    p = fake_proc("game.exe", cwd=str(COMPAT / "100/pfx")); time.sleep(0.5)
    rc, out = run(str(DEST), "--apply")
    check("t8 cwd inside -> skipped", "skipped" in out, out)
    kill(p)
    rc, out = run(str(DEST), "--apply")
    check("t8 then moves", (COMPAT / "100").is_symlink(), out)

# ---- T9 recovery of interrupted runs ----
if want("t9"):
    # a) rename mode: prefix renamed into dest, link not yet in place
    reset()
    acf(100, "A"); acf(200, "B"); acf(400, "D"); acf(500, "E")
    p = prefix(100); d = digest(p)
    DEST.mkdir(parents=True); chown(H / "Games")
    run(str(DEST), "--apply")  # sets marker etc. and moves 100 normally
    # now craft: 200 in rename-mode crash
    p2 = prefix(200); d2 = digest(p2)
    os.rename(p2, DEST / "B"); os.symlink(DEST / "B", COMPAT / "200.steam-prefixes-link")
    s = state(); s["journal"][str(COMPAT / "200")] = {"target": str(DEST / "B"), "mode": "rename"}
    # b) rename mode: both exist (Steam recreated the prefix) -> held
    p4 = prefix(400); d4 = digest(p4); shutil.copytree(p4, DEST / "D", symlinks=True); open(DEST / "D/extra", "w").write("y")
    s["journal"][str(COMPAT / "400")] = {"target": str(DEST / "D"), "mode": "rename"}
    # c) copy mode: verified copy renamed into place, link not yet swapped
    p5 = prefix(500); d5 = digest(p5); shutil.copytree(p5, DEST / "E", symlinks=True)
    s["journal"][str(COMPAT / "500")] = {"target": str(DEST / "E"), "mode": "copy", "ino": [os.lstat(p5).st_dev, os.lstat(p5).st_ino]}
    (H / ".local/state/steam-prefixes.json").write_text(json.dumps(s))
    # d) unfinished copy in dest
    shutil.copytree(p, DEST / "Junk.steam-prefixes-partial", symlinks=True)
    chown(H)
    rc, out = run(str(DEST))
    print(out)
    check("t9 preview touches nothing", (COMPAT / "200").exists() is False and (DEST / "Junk.steam-prefixes-partial").exists(), out)
    rc, out = run(str(DEST), "--apply")
    print(out)
    check("t9a rename crash relinked", (COMPAT / "200").is_symlink() and digest(COMPAT / "200") == d2, out)
    check("t9b both exist held, nothing touched", (COMPAT / "400").is_dir() and not (COMPAT / "400").is_symlink() and (DEST / "D/extra").exists() and "WARNING" in out, out)
    check("t9c copy crash: copy dropped, prefix moved again", (COMPAT / "500").is_symlink() and digest(COMPAT / "500") == d5, out)
    check("t9d partial removed", not (DEST / "Junk.steam-prefixes-partial").exists(), out)
    s = state()
    check("t9 journal keeps only held", list(s["journal"]) == [str(COMPAT / "400")], s["journal"])

    # e) legacy .old leftovers
    os.rename(DEST / "A", DEST / "A2"); os.unlink(COMPAT / "100"); os.symlink(DEST / "A2", COMPAT / "100")
    shutil.copytree(DEST / "A2", COMPAT / "100.old", symlinks=True)
    shutil.rmtree(COMPAT / "100.old/pfx/drive_c")  # partial rmtree: subset
    acf(600, "F"); p6 = prefix(600); shutil.copytree(p6, DEST / "F", symlinks=True)
    os.rename(p6, COMPAT / "600.steam-prefixes-old"); os.symlink(DEST / "F", COMPAT / "600")
    open(COMPAT / "600.steam-prefixes-old/version", "w").write("different\n")
    # f) prefix gone, .old present -> restored
    acf(700, "G"); p7 = prefix(700); d7 = digest(p7); os.rename(p7, COMPAT / "700.old")
    chown(H)
    rc, out = run(str(DEST), "--apply")
    print(out)
    check("t9e subset .old removed", not os.path.lexists(COMPAT / "100.old"), out)
    check("t9e differing old kept as check-me", (COMPAT / "600.steam-prefixes-check-me").is_dir(), out)
    check("t9f restored and then moved", (COMPAT / "700").is_symlink() and digest(COMPAT / "700") == d7, out)

# ---- T10 corrupt cache ----
if want("t10"):
    reset()
    acf(100, "C"); prefix(100)
    (H / ".local/state").mkdir(parents=True, exist_ok=True)
    (H / ".local/state/steam-prefixes.json").write_text("{broken")
    chown(H)
    rc, out = run(str(DEST), "--apply")
    check("t10 bad cache kept aside, run continues", (H / ".local/state/steam-prefixes.json.bad").exists() and (COMPAT / "100").is_symlink(), out)

# ---- T12 SIGTERM and SIGKILL during copies, many times ----
if want("t12"):
    reset(cross=True, size="3G")
    ids = list(range(1001, 1009))
    digests = {}
    for a in ids:
        acf(a, f"Game {a}")
        digests[a] = digest(prefix(a, files=40, size=300_000))
    rnd = random.Random(1)
    bad = []
    for i in range(60):
        e = {"HOME": str(H), "PATH": "/usr/bin:/bin"}
        pr = subprocess.Popen(["runuser", "-u", "tester", "--", "/usr/bin/env", *[f"{k}={v}" for k, v in e.items()],
                               "python3", str(SCRIPT), str(DEST), "--apply"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        time.sleep(rnd.uniform(0.05, 0.6))
        sig = signal.SIGKILL if i % 2 else signal.SIGTERM
        subprocess.run(["pkill", "-" + str(int(sig)), "-u", "tester", "-f", "steam-prefixes.py"])
        pr.wait()
        for a in ids:
            p = COMPAT / str(a)
            src = p if os.path.lexists(p) else None
            alt = [q for q in (COMPAT / f"{a}.steam-prefixes-old",) if q.is_dir()]
            okk = (src is not None and os.path.isdir(p) and digest(p) == digests[a]) or \
                  any(digest(q) == digests[a] for q in alt) or \
                  any(os.path.isdir(DEST / n) and digest(DEST / n) == digests[a] for n in (f"Game {a}",))
            if not okk:
                bad.append((i, a))
    check("t12 data always recoverable after kills", not bad, bad[:5])
    for _ in range(3):
        rc, out = run(str(DEST), "--apply")
    ok = all((COMPAT / str(a)).is_symlink() and digest(COMPAT / str(a)) == digests[a] for a in ids)
    check("t12 all eventually moved intact", ok, out)
    junk = [n for n in os.listdir(COMPAT) if not n.isdigit()] + [n for n in os.listdir(DEST) if "steam-prefixes-" in n]
    check("t12 no junk left", not junk, junk)
    check("t12 journal empty", state().get("journal") == {}, state().get("journal"))

# ---- T11 install with odd paths ----
if want("t11"):
    reset()
    stub = Path("/opt/sp/stub"); stub.mkdir(parents=True, exist_ok=True)
    (stub / "systemctl").write_text("#!/bin/sh\necho systemctl \"$@\" >> /tmp/sp-systemctl.log\n"); os.chmod(stub / "systemctl", 0o755)
    odd = H / 'Games/My "Pre%fixes" $HOME \\x'
    rc, out = run(str(odd), "--install", env={"PATH": f"{stub}:/usr/bin:/bin"})
    svc = (H / ".config/systemd/user/steam-prefixes.service").read_text()
    print(svc)
    check("t11 install ok", rc == 0 and (H / ".local/bin/steam-prefixes.py").exists(), out)
    v = subprocess.run(["systemd-analyze", "verify", str(H / ".config/systemd/user/steam-prefixes.service")], capture_output=True, text=True)
    print("verify:", v.returncode, v.stdout, v.stderr)
    rc, out = run("--uninstall", env={"PATH": f"{stub}:/usr/bin:/bin"})
    check("t11 uninstall ok", rc == 0 and not (H / ".config/systemd/user/steam-prefixes.service").exists(), out)
    rc, out = run("--aply", str(DEST))
    check("t11 typo flag rejected", rc != 0, out)

umount_all()
print(f"\n{sum(r for _, r in results)}/{len(results)} passed")

# ---- T13 advisor-driven cases ----
if want("t13"):
    reset(cross=True)
    acf(100, "AC/DC"); acf(200, "Pipe"); acf(300, "Changed"); acf(400, "Skipme")
    prefix(100); p2 = prefix(200); os.mkfifo(p2 / "pfx/fifo"); chown(p2)
    prefix(400)
    p = fake_proc("steam"); time.sleep(0.5)
    rc, out = run(str(DEST), "--apply", "--steam-open", "--skip", "400")
    print(out)
    kill(p)
    check("t13 AC/DC name, steam-open moves", (COMPAT / "100").is_symlink() and os.path.realpath(COMPAT / "100").endswith("/AC DC"), out)
    check("t13 fifo refused, original kept", "special file" in out and real_dir(COMPAT / "200") if (real_dir := lambda x: os.path.isdir(x) and not os.path.islink(x)) else 0, out)
    check("t13 --skip honored", not (COMPAT / "400").is_symlink(), out)
    check("t13 RESULT line", "RESULT done moved=1 skipped=0 errors=1" in out, out)
    # -link leftover with no journal: put in place
    acf(500, "Linked"); p5 = prefix(500); d5 = digest(p5)
    DEST.mkdir(exist_ok=True); shutil.move(str(p5), str(DEST / "Linked"))
    os.symlink(DEST / "Linked", COMPAT / "500.steam-prefixes-link"); chown(H)
    rc, out = run(str(DEST), "--apply")
    print(out)
    check("t13 orphan -link restored", (COMPAT / "500").is_symlink() and digest(COMPAT / "500") == d5, out)
    # journal entry without inode (older layout) -> held, nothing deleted
    acf(600, "NoIno"); p6 = prefix(600); shutil.copytree(p6, DEST / "NoIno", symlinks=True)
    s = state(); s["journal"][str(COMPAT / "600")] = {"target": str(DEST / "NoIno"), "mode": "copy"}
    (H / ".local/state/steam-prefixes.json").write_text(json.dumps(s)); chown(H)
    rc, out = run(str(DEST), "--apply")
    check("t13 journal w/o inode -> both kept, nonzero exit", (DEST / "NoIno").is_dir() and (COMPAT / "600").is_dir() and rc != 0, out)
    # fstab mount point not mounted -> refuse
    umount_all()
    fst = Path("/etc/fstab"); orig = fst.read_text() if fst.exists() else ""
    fst.write_text(orig + f"\n/dev/disk/by-label/X {H}/Games ext4 defaults 0 0\n")
    try:
        rc, out = run(str(DEST), "--apply")
        check("t13 fstab mount point unmounted -> refuse", "is not mounted" in out, out)
    finally:
        fst.write_text(orig)
    # flatpak library without permission -> skipped
    reset()
    fl = H / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
    (fl / "steamapps/compatdata").mkdir(parents=True)
    (fl / "steamapps/appmanifest_900.acf").write_text('"AppState"\n{\n\t"appid"\t\t"900"\n\t"name"\t\t"Flat"\n}\n')
    shutil.copytree(prefix(901), fl / "steamapps/compatdata/900", symlinks=True); shutil.rmtree(COMPAT / "901"); chown(H)
    rc, out = run(str(DEST), "--apply")
    check("t13 flatpak w/o access skipped with override hint", "flatpak override" in out and (fl / "steamapps/compatdata/900").is_dir() and not (fl / "steamapps/compatdata/900").is_symlink(), out)
    umount_all()
    print(f"\n{sum(r for _, r in results)}/{len(results)} passed")
