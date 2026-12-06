#!/usr/bin/env python3
"""
================================================================================
  OPC V7 for Linux  |  Optimal Performance Cleaner  |  by Bradley Williams
  The Linux edition of OPC V7: cleanup, repair, tuning and Remote Desktop
  in one window.

  Runs on any desktop Linux with Python 3.8+ and GTK 3 (PyGObject), which
  Ubuntu, Debian, Mint, Pop!_OS, Fedora, openSUSE, Arch and their spins
  already ship. Works with apt, dnf, pacman and zypper.

  Start it with:   ./opc-v7  or  python3 opc-v7-linux.py
  The window runs as you. Steps that need root are sent to one helper
  started with pkexec, so you type your password once per run.

  License: Perpetual Free License. Free to use, share and distribute.
================================================================================
"""
import datetime
import glob
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

APP_VERSION = "7.0.0"
APP_ID = "opcv7"
SCRIPT = os.path.realpath(__file__)
HERE = os.path.dirname(SCRIPT)
SNAP_NAME = "OPC V7 - before optimization"
SYSCTL_FILE = "/etc/sysctl.d/90-opc-v7.conf"

# ------------------------------------------------------------------------------
#  Small helpers (shared by the window and the root helper)
# ------------------------------------------------------------------------------


class TaskError(Exception):
    pass


class Stopped(Exception):
    pass


def which(*names):
    for n in names:
        p = shutil.which(n, path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin")
        if p:
            return p
    return None


def human(n):
    n = float(max(n, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def read(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def os_release():
    info = {}
    for line in read("/etc/os-release").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k] = v.strip().strip('"')
    return info


def package_manager():
    for pm in ("apt-get", "dnf", "pacman", "zypper"):
        if which(pm):
            return pm.replace("-get", "")
    return None


def path_size(path):
    total = 0
    if os.path.isfile(path) and not os.path.islink(path):
        try:
            return os.lstat(path).st_size
        except OSError:
            return 0
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def remove_contents(path, older_than_days=None, skip=()):
    """Delete everything inside path. Returns bytes freed. Never follows links."""
    freed = 0
    if not os.path.isdir(path) or os.path.islink(path):
        return 0
    cutoff = time.time() - older_than_days * 86400 if older_than_days else None
    try:
        entries = os.listdir(path)
    except OSError:
        return 0
    for name in entries:
        if any(re.match(s, name) for s in skip):
            continue
        p = os.path.join(path, name)
        try:
            st = os.lstat(p)
            if cutoff and max(st.st_mtime, st.st_atime) > cutoff:
                continue
            if os.path.isdir(p) and not os.path.islink(p):
                if cutoff:
                    freed += remove_contents(p, older_than_days)
                    try:
                        os.rmdir(p)
                    except OSError:
                        pass
                else:
                    size = path_size(p)
                    shutil.rmtree(p, ignore_errors=True)
                    if not os.path.exists(p):
                        freed += size
            elif os.path.isfile(p) or os.path.islink(p):
                os.unlink(p)
                freed += st.st_size
        except OSError:
            pass
    return freed


def systemd_unit_exists(unit):
    try:
        out = subprocess.run(["systemctl", "list-unit-files", unit, "--no-legend", "--no-pager"],
                             capture_output=True, text=True, timeout=10).stdout
        return unit in out
    except Exception:
        return False


def unit_state(unit, user=False):
    cmd = ["systemctl"] + (["--user"] if user else [])
    try:
        active = subprocess.run(cmd + ["is-active", unit], capture_output=True, text=True, timeout=5).stdout.strip()
        enabled = subprocess.run(cmd + ["is-enabled", unit], capture_output=True, text=True, timeout=5).stdout.strip()
        return active, enabled
    except Exception:
        return "unknown", "unknown"


# ------------------------------------------------------------------------------
#  Run context: logging, commands, stop
# ------------------------------------------------------------------------------


class Ctx:
    def __init__(self, emit, home, user, uid, logdir, stop_event):
        self.emit = emit
        self.home = home
        self.user = user
        self.uid = uid
        self.logdir = logdir
        self.stop = stop_event
        self.proc = None
        self.protect = False  # True while a package manager runs: stop waits instead of killing
        self.pm = package_manager()
        self.osr = os_release()

    def log(self, lvl, msg):
        self.emit({"t": "log", "lvl": lvl, "msg": msg})

    def check(self):
        if self.stop.is_set():
            raise Stopped()

    def kill(self):
        p = self.proc
        if self.protect and p and p.poll() is None:
            self.log("warn", "Waiting for the package manager to finish. Stopping it mid-install can break packages.")
            return
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                time.sleep(1.5)
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass

    def run(self, cmd, timeout=None, env=None, quiet=False, max_lines=300):
        """Run a command, stream its output to the log, return the exit code."""
        self.check()
        self.log("cmd", "$ " + " ".join(cmd))
        full_env = dict(os.environ)
        full_env.update({"LC_ALL": "C", "LANG": "C"})
        if env:
            full_env.update(env)
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 env=full_env, start_new_session=True)
        except OSError as e:
            raise TaskError("could not start %s: %s" % (cmd[0], e))
        self.proc = p
        timer = None
        if timeout:
            timer = threading.Timer(timeout, self.kill)
            timer.start()
        shown = 0
        try:
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\n").split("\r")[-1].rstrip()
                if not line or quiet:
                    continue
                shown += 1
                if shown <= max_lines:
                    self.log("out", line[:400])
                elif shown == max_lines + 1:
                    self.log("out", "... more output hidden")
            p.wait()
        finally:
            if timer:
                timer.cancel()
            self.proc = None
        self.check()
        return p.returncode

    def must(self, cmd, **kw):
        rc = self.run(cmd, **kw)
        if rc != 0:
            raise TaskError("%s exited with code %d" % (os.path.basename(cmd[0]), rc))
        return rc

    def out(self, cmd, timeout=60):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                  env=dict(os.environ, LC_ALL="C")).stdout
        except Exception:
            return ""


def pm_install(c, pkgs):
    """pkgs maps package manager -> list of packages."""
    names = pkgs.get(c.pm)
    if not c.pm or not names:
        raise TaskError("no package manager this app knows (apt, dnf, pacman, zypper)")
    c.protect = True
    if c.pm == "apt":
        env = {"DEBIAN_FRONTEND": "noninteractive"}
        c.run(["apt-get", "-q", "-o", "DPkg::Lock::Timeout=120", "update"], env=env, max_lines=20)
        c.must(["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=120", "install"] + names, env=env, max_lines=60)
    elif c.pm == "dnf":
        c.must(["dnf", "-y", "install"] + names, max_lines=60)
    elif c.pm == "pacman":
        c.must(["pacman", "-S", "--needed", "--noconfirm"] + names, max_lines=60)
    elif c.pm == "zypper":
        c.must(["zypper", "-n", "install"] + names, max_lines=60)


def sysctl_set(c, values):
    """Persist values in our own sysctl.d file and apply them now."""
    current = {}
    for line in read(SYSCTL_FILE).splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    current.update(values)
    body = "# Written by OPC V7. Delete this file to undo.\n" + "".join("%s = %s\n" % kv for kv in sorted(current.items()))
    with open(SYSCTL_FILE, "w") as f:
        f.write(body)
    for k, v in values.items():
        c.run(["sysctl", "-w", "%s=%s" % (k, v)])
    c.log("ok", "Saved to %s" % SYSCTL_FILE)


def write_conf(c, path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("# Written by OPC V7. Delete this file to undo.\n" + body)
    c.log("ok", "Wrote %s" % path)


def as_user_env(c):
    return {"HOME": c.home}


# ------------------------------------------------------------------------------
#  Task catalog
#  Risk: Safe | Moderate | Advanced     Flags: Slow, Reboot     root: needs pkexec
# ------------------------------------------------------------------------------

CATALOG = []
TASKS = {}


def task(tid, group, name, desc, risk, flags=(), root=True):
    def deco(fn):
        t = {"id": tid, "group": group, "name": name, "desc": desc, "risk": risk,
             "flags": list(flags), "root": root, "fn": fn}
        TASKS[tid] = t
        if group:
            CATALOG.append(t)
        return fn
    return deco


# ---------------------------------------------------------------- Cleanup

@task("snapshot", "Cleanup", "Create a system snapshot",
      "Saves a Timeshift snapshot (or a Snapper one on openSUSE and Fedora setups that use it) before anything "
      "else runs, so system changes can be rolled back. Skipped with a note if neither is installed.", "Safe", ["Slow"])
def t_snapshot(c):
    if which("timeshift"):
        c.must(["timeshift", "--create", "--scripted", "--comments", SNAP_NAME], timeout=3600)
    elif which("snapper") and "root" in c.out(["snapper", "list-configs"]):
        c.must(["snapper", "-c", "root", "create", "-d", SNAP_NAME])
    else:
        c.log("warn", "Neither Timeshift nor Snapper is installed. Use Overview > Snapshots to install Timeshift.")
        return "skip"


@task("tmp", "Cleanup", "Old temporary files",
      "Removes files in /tmp and /var/tmp that nobody has touched for 2 days. Sockets and session folders "
      "that running programs use are left alone.", "Safe")
def t_tmp(c):
    skip = (r"^\.X11-unix$", r"^\.ICE-unix$", r"^\.X\d+-lock$", r"^\.font-unix$", r"^\.XIM-unix$",
            r"^systemd-private-", r"^snap-private-tmp$", r"^tmux-", r"^ssh-", r"^\.Test-unix$")
    freed = remove_contents("/tmp", 2, skip) + remove_contents("/var/tmp", 2, skip)
    c.log("ok", "Freed %s" % human(freed))


@task("pkgcache", "Cleanup", "Package download cache",
      "Deletes package files your package manager already installed. Pacman keeps the 2 newest versions "
      "of each package so you can still downgrade.", "Safe")
def t_pkgcache(c):
    dirs = {"apt": ["/var/cache/apt/archives"], "dnf": ["/var/cache/dnf", "/var/cache/libdnf5"],
            "pacman": ["/var/cache/pacman/pkg"], "zypper": ["/var/cache/zypp/packages"]}.get(c.pm, [])
    before = sum(path_size(d) for d in dirs)
    if c.pm == "apt":
        c.must(["apt-get", "-o", "DPkg::Lock::Timeout=120", "clean"])
    elif c.pm == "dnf":
        c.must(["dnf", "clean", "packages"])
    elif c.pm == "pacman":
        if which("paccache"):
            c.run(["paccache", "-rk2"])
            c.run(["paccache", "-ruk0"])
        else:
            c.run(["pacman", "-Sc", "--noconfirm"])
    elif c.pm == "zypper":
        c.must(["zypper", "-n", "clean", "--all"])
    else:
        return "skip"
    c.log("ok", "Freed %s" % human(before - sum(path_size(d) for d in dirs)))


@task("crash", "Cleanup", "Crash reports and core dumps",
      "Removes saved crash reports and core dumps from /var/crash, systemd-coredump and ABRT.", "Safe")
def t_crash(c):
    freed = 0
    for d in ("/var/crash", "/var/lib/systemd/coredump", "/var/spool/abrt", "/var/lib/apport/coredump"):
        freed += remove_contents(d)
    c.log("ok", "Freed %s" % human(freed))


@task("journal", "Cleanup", "Trim the system journal",
      "Keeps the last 2 weeks of system logs and no more than 500 MB, and deletes the rest.", "Safe")
def t_journal(c):
    before = path_size("/var/log/journal")
    c.run(["journalctl", "--vacuum-time=2weeks"])
    c.run(["journalctl", "--vacuum-size=500M"])
    c.log("ok", "Freed %s" % human(before - path_size("/var/log/journal")))


@task("thumbs", "Cleanup", "Thumbnail cache",
      "Clears the picture and video thumbnails your file manager saved. They are rebuilt as you browse.",
      "Safe", root=False)
def t_thumbs(c):
    freed = remove_contents(os.path.join(c.home, ".cache", "thumbnails"))
    c.log("ok", "Freed %s" % human(freed))


@task("browsers", "Cleanup", "Browser caches",
      "Clears the disk cache of Chrome, Chromium, Edge, Brave, Vivaldi, Opera and Firefox, including Snap "
      "and Flatpak installs. Logins, history and cookies are not touched. Close browsers first for the best result.",
      "Safe", root=False)
def t_browsers(c):
    h = c.home
    chromium = ["google-chrome", "google-chrome-beta", "chromium", "microsoft-edge", "BraveSoftware/Brave-Browser",
                "vivaldi", "opera"]
    pats = []
    for b in chromium:
        for base in (h + "/.cache/" + b, h + "/snap/chromium/common/.cache/chromium",
                     h + "/.var/app/com.google.Chrome/cache/" + b, h + "/.var/app/com.brave.Browser/cache/" + b,
                     h + "/.var/app/org.chromium.Chromium/cache/" + b, h + "/.var/app/com.microsoft.Edge/cache/" + b):
            pats += [base + "/*/Cache", base + "/*/Code Cache", base + "/*/GPUCache"]
    for fx in (h + "/.cache/mozilla/firefox", h + "/snap/firefox/common/.cache/mozilla/firefox",
               h + "/.var/app/org.mozilla.firefox/cache/mozilla/firefox", h + "/.cache/librewolf"):
        pats += [fx + "/*/cache2", fx + "/*/startupCache"]
    freed = 0
    seen = set()
    for pat in pats:
        for d in glob.glob(pat):
            if d not in seen:
                seen.add(d)
                freed += remove_contents(d)
    c.log("ok", "Cleared %d cache folders, freed %s" % (len(seen), human(freed)))


@task("devcache", "Cleanup", "Developer tool caches",
      "Clears download caches for pip, npm, yarn, pnpm and the Go build cache. Tools download what they need "
      "again on the next install.", "Safe", root=False)
def t_devcache(c):
    h = c.home
    freed = 0
    for d in (h + "/.cache/pip", h + "/.npm/_cacache", h + "/.cache/yarn", h + "/.cache/pnpm",
              h + "/.local/share/pnpm/store", h + "/.cache/go-build"):
        freed += remove_contents(d)
    c.log("ok", "Freed %s" % human(freed))


@task("orphans", "Cleanup", "Remove unused packages",
      "Uninstalls packages nothing depends on any more, such as old kernels on Ubuntu and Debian. Check the "
      "log if you installed something by hand as a dependency.", "Moderate")
def t_orphans(c):
    c.protect = True
    if c.pm == "apt":
        c.must(["apt-get", "-y", "-o", "DPkg::Lock::Timeout=120", "autoremove", "--purge"],
               env={"DEBIAN_FRONTEND": "noninteractive"})
    elif c.pm == "dnf":
        c.must(["dnf", "-y", "autoremove"])
    elif c.pm == "pacman":
        orphans = c.out(["pacman", "-Qdtq"]).split()
        if orphans:
            c.must(["pacman", "-Rns", "--noconfirm"] + orphans)
        else:
            c.log("ok", "No orphaned packages")
    elif c.pm == "zypper":
        c.log("warn", "zypper has no safe one-step autoremove. Review: zypper packages --unneeded")
        c.run(["zypper", "-n", "packages", "--unneeded"], max_lines=40)
    else:
        return "skip"


@task("flatsnap", "Cleanup", "Unused Flatpak runtimes and old Snap versions",
      "Removes Flatpak runtimes no app uses and the disabled older Snap revisions Ubuntu keeps around.", "Moderate")
def t_flatsnap(c):
    c.protect = True
    did = False
    if which("flatpak"):
        did = True
        c.run(["flatpak", "uninstall", "--unused", "-y", "--noninteractive"])
    if which("snap"):
        did = True
        n = 0
        for line in c.out(["snap", "list", "--all"]).splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and "disabled" in line:
                c.run(["snap", "remove", parts[0], "--revision=" + parts[2]])
                n += 1
        c.log("ok", "Removed %d old Snap revisions" % n)
    if not did:
        c.log("info", "Neither Flatpak nor Snap is installed")
        return "skip"


@task("trash", "Cleanup", "Empty the Trash",
      "Permanently deletes everything in your Trash.", "Moderate", root=False)
def t_trash(c):
    base = os.path.join(c.home, ".local", "share", "Trash")
    freed = remove_contents(base + "/files") + remove_contents(base + "/info") + remove_contents(base + "/expunged")
    c.log("ok", "Freed %s" % human(freed))


@task("journalall", "Cleanup", "Clear the whole system journal",
      "Saves the last 7 days of logs to the OPC logs folder, then deletes every journal entry. You lose the "
      "troubleshooting trail on this machine.", "Advanced")
def t_journalall(c):
    os.makedirs(c.logdir, exist_ok=True)
    dest = os.path.join(c.logdir, "journal-backup-%s.txt" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    with open(dest, "w") as f:
        subprocess.run(["journalctl", "--since", "-7d", "--no-pager"], stdout=f, stderr=subprocess.DEVNULL)
    try:
        os.chown(dest, c.uid, -1)
    except OSError:
        pass
    c.log("ok", "Backup saved to %s (%s)" % (dest, human(path_size(dest))))
    c.run(["journalctl", "--rotate"])
    c.must(["journalctl", "--vacuum-time=1s"])


# ---------------------------------------------------------------- Repair & Health

@task("pkgrepair", "Repair & Health", "Repair the package database",
      "Finishes interrupted installs and fixes broken dependencies (dpkg --configure -a and apt -f install on "
      "Debian and Ubuntu, dnf check, pacman -Dk or zypper verify elsewhere).", "Safe")
def t_pkgrepair(c):
    c.protect = True
    if c.pm == "apt":
        env = {"DEBIAN_FRONTEND": "noninteractive"}
        c.must(["dpkg", "--configure", "-a"], env=env)
        c.must(["apt-get", "-y", "-o", "DPkg::Lock::Timeout=120", "-f", "install"], env=env)
    elif c.pm == "dnf":
        c.run(["dnf", "check"])
    elif c.pm == "pacman":
        c.run(["pacman", "-Dk"])
    elif c.pm == "zypper":
        c.run(["zypper", "-n", "verify"])
    else:
        return "skip"


@task("updates", "Repair & Health", "Install all updates",
      "Installs system updates from your package manager, then Flatpak and Snap updates. On Arch this is a full "
      "pacman -Syu. A new kernel needs a restart.", "Moderate", ["Slow", "Reboot"])
def t_updates(c):
    c.protect = True
    if c.pm == "apt":
        env = {"DEBIAN_FRONTEND": "noninteractive"}
        c.must(["apt-get", "-q", "-o", "DPkg::Lock::Timeout=120", "update"], env=env, max_lines=40)
        c.must(["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=120", "-o", "Dpkg::Options::=--force-confold",
                "upgrade"], env=env, timeout=7200, max_lines=200)
    elif c.pm == "dnf":
        c.must(["dnf", "-y", "upgrade", "--refresh"], timeout=7200, max_lines=200)
    elif c.pm == "pacman":
        c.must(["pacman", "-Syu", "--noconfirm"], timeout=7200, max_lines=200)
    elif c.pm == "zypper":
        c.must(["zypper", "-n", "--non-interactive-include-reboot-patches", "update"], timeout=7200, max_lines=200)
    if which("flatpak"):
        c.run(["flatpak", "update", "-y", "--noninteractive"], max_lines=60)
    if which("snap"):
        c.run(["snap", "refresh"], max_lines=40)
    if os.path.exists("/var/run/reboot-required"):
        c.log("warn", "Restart required to finish the updates")


@task("smart", "Repair & Health", "Disk health report",
      "Shows model, size, type and SMART health for every disk, with temperature and wear when the drive "
      "reports them. Read-only. Install smartmontools for the full report.", "Safe")
def t_smart(c):
    c.run(["lsblk", "-d", "-e", "7,11", "-o", "NAME,MODEL,SIZE,ROTA,TRAN"], max_lines=40)
    if not which("smartctl"):
        c.log("warn", "smartctl not found. Install the smartmontools package for health and wear data.")
        return
    keys = re.compile(r"(overall-health|SMART Health Status|Temperature|Percentage Used|Power_On_Hours|"
                      r"Power On Hours|Reallocated_Sector|Wear_Leveling|Media and Data Integrity|Available Spare:)")
    for dev in c.out(["lsblk", "-dnpo", "NAME,TYPE", "-e", "7,11"]).splitlines():
        parts = dev.split()
        if len(parts) < 2 or parts[1] != "disk":
            continue
        c.log("step", parts[0])
        lines = [l.strip() for l in c.out(["smartctl", "-H", "-A", parts[0]], 60).splitlines() if keys.search(l)]
        for l in lines[:10] or ["No SMART data (USB adapters often hide it)"]:
            lvl = "err" if ("FAILED" in l and "PASSED" not in l) else "out"
            c.log(lvl, re.sub(r"\s{2,}", "  ", l))


@task("trim", "Repair & Health", "TRIM SSDs",
      "Runs fstrim on every mounted filesystem that supports it, so SSDs keep their write speed.", "Safe")
def t_trim(c):
    c.run(["fstrim", "-av"])


@task("failed", "Repair & Health", "Failed services report",
      "Lists system and user services that failed to start, so you know what to look at. Read-only.",
      "Safe", root=False)
def t_failed(c):
    sys_failed = c.out(["systemctl", "--failed", "--no-legend", "--plain", "--no-pager"]).strip()
    usr_failed = c.out(["systemctl", "--user", "--failed", "--no-legend", "--plain", "--no-pager"]).strip()
    if not sys_failed and not usr_failed:
        c.log("ok", "No failed services")
    for line in (sys_failed + "\n" + usr_failed).splitlines():
        if line.strip():
            c.log("warn", line.split()[0] + "  failed")


@task("firmware", "Repair & Health", "Firmware update check",
      "Asks fwupd whether your BIOS, SSD, dock or other devices have firmware updates. Read-only, install "
      "them from GNOME Software, KDE Discover or fwupdmgr update.", "Safe", root=False)
def t_firmware(c):
    if not which("fwupdmgr"):
        c.log("info", "fwupd is not installed")
        return "skip"
    c.run(["fwupdmgr", "get-updates", "--no-unreported-check", "--no-metadata-check"], timeout=120, max_lines=60)


@task("printq", "Repair & Health", "Clear the print queue",
      "Cancels every stuck print job on every printer.", "Safe")
def t_printq(c):
    if not which("cancel"):
        c.log("info", "CUPS is not installed")
        return "skip"
    c.run(["cancel", "-a", "-x"])


@task("fonts", "Repair & Health", "Rebuild font cache",
      "Fixes missing or wrong fonts after installing new ones.", "Safe", root=False)
def t_fonts(c):
    c.must(["fc-cache", "-f"])


# ---------------------------------------------------------------- Memory & Power

@task("ram", "Memory & Power", "Drop file cache",
      "Writes pending data to disk and drops the page cache. Linux uses spare RAM as cache on purpose, so this "
      "mostly helps before a benchmark or after copying huge files.", "Safe")
def t_ram(c):
    def avail():
        m = re.search(r"MemAvailable:\s+(\d+)", read("/proc/meminfo"))
        return int(m.group(1)) * 1024 if m else 0
    before = avail()
    c.run(["sync"])
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("1\n")
    c.log("ok", "Available memory %s -> %s" % (human(before), human(avail())))


@task("swappiness", "Memory & Power", "Prefer RAM over swap",
      "Sets swappiness to 10 and cache pressure to 50, so desktop apps stay in RAM longer instead of going "
      "to swap. Saved in /etc/sysctl.d.", "Moderate")
def t_swappiness(c):
    sysctl_set(c, {"vm.swappiness": "10", "vm.vfs_cache_pressure": "50"})


@task("power", "Memory & Power", "Performance power profile",
      "Switches to the performance profile with power-profiles-daemon, TuneD or the CPU governor. Uses more "
      "power and runs warmer on laptops.", "Moderate")
def t_power(c):
    if which("powerprofilesctl") and "performance" in c.out(["powerprofilesctl", "list"]):
        c.must(["powerprofilesctl", "set", "performance"])
    elif which("tuned-adm"):
        c.must(["tuned-adm", "profile", "throughput-performance"])
    elif glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"):
        n = 0
        for g in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"):
            try:
                with open(g, "w") as f:
                    f.write("performance")
                n += 1
            except OSError:
                pass
        c.log("ok", "Set performance governor on %d CPUs (until the next restart)" % n)
    else:
        c.log("info", "No power profile tool found")
        return "skip"


@task("swapreset", "Memory & Power", "Move swap back into RAM",
      "Turns swap off and on again so swapped-out apps load back into memory. Only runs when there is enough "
      "free RAM, and can freeze the desktop for a minute while it works.", "Advanced", ["Slow"])
def t_swapreset(c):
    mi = read("/proc/meminfo")
    g = lambda k: int(re.search(k + r":\s+(\d+)", mi).group(1)) * 1024
    used = g("SwapTotal") - g("SwapFree")
    if used <= 0:
        c.log("ok", "Swap is empty, nothing to do")
        return
    if g("MemAvailable") < used + 512 * 1024 * 1024:
        c.log("warn", "Not enough free RAM to hold %s of swap. Skipped." % human(used))
        return "skip"
    c.must(["swapoff", "-a"], timeout=1800)
    c.must(["swapon", "-a"])
    c.log("ok", "Moved %s from swap into RAM" % human(used))


# ---------------------------------------------------------------- Services & Apps

@task("svc-extra", "Services & Apps", "Rarely needed services",
      "Disables ModemManager and cups-browsed when present. Mobile broadband modems stop working and network "
      "printers no longer appear on their own (add them by hand).", "Moderate")
def t_svc_extra(c):
    for u in ("ModemManager.service", "cups-browsed.service"):
        if systemd_unit_exists(u):
            c.run(["systemctl", "disable", "--now", u])
        else:
            c.log("out", "%s not installed" % u)


@task("svc-discovery", "Services & Apps", "Bluetooth and network discovery off",
      "Disables Bluetooth and Avahi. Bluetooth headsets, mice and keyboards stop working, and .local names, "
      "AirPrint and shared-folder discovery go away.", "Advanced")
def t_svc_discovery(c):
    for u in ("bluetooth.service", "avahi-daemon.service", "avahi-daemon.socket"):
        if systemd_unit_exists(u):
            c.run(["systemctl", "disable", "--now", u])


@task("indexer", "Services & Apps", "Turn off file indexing",
      "Stops GNOME Tracker or KDE Baloo from indexing your files. Search in the file manager and app launcher "
      "gets slower and finds fewer files.", "Advanced", root=False)
def t_indexer(c):
    did = False
    for b in ("balooctl6", "balooctl"):
        if which(b):
            c.run([b, "disable"])
            did = True
            break
    for u in ("tracker-miner-fs-3.service", "tracker-extract-3.service", "localsearch-3.service",
              "localsearch-control-3.service"):
        if u in c.out(["systemctl", "--user", "list-unit-files", u, "--no-legend"]):
            c.run(["systemctl", "--user", "mask", "--now", u])
            did = True
    for t in ("tracker3", "localsearch"):
        if which(t):
            c.run([t, "reset", "-s", "-r"])
            break
    if not did:
        c.log("info", "No Tracker or Baloo indexer found")
        return "skip"


# ---------------------------------------------------------------- System Tweaks

@task("anim", "System Tweaks", "Turn off desktop animations",
      "Switches off window and menu animations in GNOME, KDE Plasma and Cinnamon so the desktop feels instant.",
      "Safe", root=False)
def t_anim(c):
    did = False
    if which("gsettings"):
        schemas = c.out(["gsettings", "list-schemas"])
        if "org.gnome.desktop.interface" in schemas:
            c.run(["gsettings", "set", "org.gnome.desktop.interface", "enable-animations", "false"])
            did = True
        if "org.cinnamon" in schemas.split():
            c.run(["gsettings", "set", "org.cinnamon", "desktop-effects-workspace", "false"])
            did = True
    kw = which("kwriteconfig6", "kwriteconfig5")
    if kw:
        c.run([kw, "--file", "kdeglobals", "--group", "KDE", "--key", "AnimationDurationFactor", "0"])
        did = True
    if not did:
        c.log("info", "No supported desktop settings found")
        return "skip"


@task("inotify", "System Tweaks", "More file watchers",
      "Raises the inotify watch limit to 524288, which stops VS Code, IDEs, Syncthing and Dropbox from "
      "complaining on large folders.", "Safe")
def t_inotify(c):
    sysctl_set(c, {"fs.inotify.max_user_watches": "524288", "fs.inotify.max_user_instances": "1024"})


@task("journalcap", "System Tweaks", "Cap journal size at 500 MB",
      "Stops the system journal from growing past 500 MB, so logs never fill the disk again.", "Moderate")
def t_journalcap(c):
    write_conf(c, "/etc/systemd/journald.conf.d/90-opc-v7.conf", "[Journal]\nSystemMaxUse=500M\n")
    c.run(["systemctl", "restart", "systemd-journald"])


@task("shutdown", "System Tweaks", "Faster shutdown",
      "Gives stuck services 10 seconds to stop instead of 90 when you shut down or restart. Apps get less time "
      "to save, so save your work first.", "Moderate")
def t_shutdown(c):
    body = "[Manager]\nDefaultTimeoutStopSec=10s\n"
    write_conf(c, "/etc/systemd/system.conf.d/90-opc-v7.conf", body)
    write_conf(c, "/etc/systemd/user.conf.d/90-opc-v7.conf", body)
    c.run(["systemctl", "daemon-reload"])


@task("grub", "System Tweaks", "Shorter boot menu wait",
      "Sets the GRUB menu timeout to 2 seconds and rebuilds the GRUB config. A backup of /etc/default/grub is "
      "saved to the OPC logs folder. Skipped on systemd-boot.", "Advanced", ["Reboot"])
def t_grub(c):
    c.protect = True
    path = "/etc/default/grub"
    text = read(path)
    if not text:
        c.log("info", "No /etc/default/grub on this system")
        return "skip"
    os.makedirs(c.logdir, exist_ok=True)
    backup = os.path.join(c.logdir, "grub-backup-%s" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(path, backup)
    c.log("ok", "Backup saved to %s" % backup)
    if re.search(r"^GRUB_TIMEOUT=", text, re.M):
        text = re.sub(r"^GRUB_TIMEOUT=.*$", "GRUB_TIMEOUT=2", text, flags=re.M)
    else:
        text += "\nGRUB_TIMEOUT=2\n"
    with open(path, "w") as f:
        f.write(text)
    if which("update-grub"):
        c.must(["update-grub"])
    elif which("grub2-mkconfig"):
        out = "/boot/grub2/grub.cfg" if os.path.exists("/boot/grub2/grub.cfg") else "/boot/grub/grub.cfg"
        c.must(["grub2-mkconfig", "-o", out])
    elif which("grub-mkconfig"):
        c.must(["grub-mkconfig", "-o", "/boot/grub/grub.cfg"])
    else:
        raise TaskError("no GRUB config tool found, restore the backup if needed")


# ---------------------------------------------------------------- Network

@task("dns", "Network", "Flush DNS and ARP cache",
      "Clears stale name lookups and the neighbour table. No disconnect.", "Safe")
def t_dns(c):
    if which("resolvectl"):
        c.run(["resolvectl", "flush-caches"])
    if which("nscd"):
        c.run(["nscd", "-i", "hosts"])
    if which("ip"):
        c.run(["ip", "neigh", "flush", "all"])


@task("bbr", "Network", "TCP BBR congestion control",
      "Switches TCP to Google's BBR with the fq scheduler, which keeps downloads and video calls smoother on "
      "busy or lossy links. Saved in /etc/sysctl.d.", "Moderate")
def t_bbr(c):
    c.run(["modprobe", "tcp_bbr"])
    if "bbr" not in read("/proc/sys/net/ipv4/tcp_available_congestion_control"):
        c.log("warn", "This kernel has no BBR module")
        return "skip"
    write_conf(c, "/etc/modules-load.d/opc-v7.conf", "tcp_bbr\n")
    sysctl_set(c, {"net.core.default_qdisc": "fq", "net.ipv4.tcp_congestion_control": "bbr"})


@task("wifips", "Network", "Wi-Fi power saving off",
      "Stops NetworkManager from putting the Wi-Fi card to sleep between packets. Fixes lag spikes and "
      "drop-outs. Applies the next time Wi-Fi connects.", "Moderate")
def t_wifips(c):
    if not os.path.isdir("/etc/NetworkManager"):
        c.log("info", "NetworkManager is not installed")
        return "skip"
    write_conf(c, "/etc/NetworkManager/conf.d/90-opc-v7-wifi.conf", "[connection]\nwifi.powersave = 2\n")
    c.run(["systemctl", "reload", "NetworkManager"])


@task("netrestart", "Network", "Restart networking",
      "Restarts NetworkManager or systemd-networkd. Fixes a stuck connection, but drops the network for a few "
      "seconds. Do not run this over SSH or Remote Desktop.", "Advanced")
def t_netrestart(c):
    for u in ("NetworkManager.service", "systemd-networkd.service"):
        if unit_state(u)[0] == "active":
            c.must(["systemctl", "restart", u])
            return
    c.log("info", "No known network service is running")
    return "skip"


# ---------------------------------------------------------------- Privacy

@task("telemetry", "Privacy", "Crash reporting and usage reports off",
      "Turns off Apport, Whoopsie, ABRT, Popularity Contest, Ubuntu's MOTD news and Ubuntu Pro ads in apt, "
      "whichever this system has.", "Safe")
def t_telemetry(c):
    for u in ("apport.service", "whoopsie.service", "abrtd.service", "apport-autoreport.path"):
        if systemd_unit_exists(u):
            c.run(["systemctl", "disable", "--now", u])
    for path, key, val in (("/etc/default/apport", "enabled", "0"),
                           ("/etc/popularity-contest.conf", "PARTICIPATE", '"no"'),
                           ("/etc/default/motd-news", "ENABLED", "0")):
        text = read(path)
        if text:
            new = re.sub(r"^%s=.*$" % key, "%s=%s" % (key, val), text, flags=re.M)
            if new != text:
                with open(path, "w") as f:
                    f.write(new)
                c.log("ok", "%s: %s=%s" % (path, key, val))
    if which("pro"):
        c.run(["pro", "config", "set", "apt_news=false"])


# ---------------------------------------------------------------- Reports

@task("startup", "Reports", "Startup apps report",
      "Lists the apps and services that start with your session and with the system, plus the slowest parts "
      "of the last boot. Read-only.", "Safe", root=False)
def t_startup(c):
    c.log("step", "Session autostart")
    seen = {}
    for d in ("/etc/xdg/autostart", os.path.join(c.home, ".config", "autostart")):
        for f in sorted(glob.glob(d + "/*.desktop")):
            seen[os.path.basename(f)] = f
    for name, f in sorted(seen.items()):
        text = read(f)
        if re.search(r"^Hidden=true", text, re.M) or re.search(r"^X-GNOME-Autostart-enabled=false", text, re.M):
            continue
        if re.search(r"^OnlyShowIn=", text, re.M):
            desk = os.environ.get("XDG_CURRENT_DESKTOP", "")
            only = re.search(r"^OnlyShowIn=(.*)$", text, re.M).group(1)
            if desk and not any(x in only for x in desk.split(":")):
                continue
        m = re.search(r"^Name=(.*)$", text, re.M)
        c.log("out", "%-40s %s" % ((m.group(1) if m else name)[:40], f))
    c.log("step", "Enabled system services")
    for line in c.out(["systemctl", "list-unit-files", "--type=service", "--state=enabled", "--no-legend",
                       "--no-pager"]).splitlines():
        if line.strip():
            c.log("out", line.split()[0])
    c.log("step", "Slowest parts of the last boot")
    for line in c.out(["systemd-analyze", "blame", "--no-pager"]).splitlines()[:10]:
        c.log("out", line.strip())


@task("bigdirs", "Reports", "Largest folders in your home",
      "Lists the 15 biggest folders under your home folder so you can see where the space went. Read-only.",
      "Safe", root=False)
def t_bigdirs(c):
    out = c.out(["du", "-x", "-d", "2", "-B1", c.home], timeout=600)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].isdigit() and parts[1] != c.home:
            rows.append((int(parts[0]), parts[1]))
    for size, path in sorted(rows, reverse=True)[:15]:
        c.log("out", "%10s  %s" % (human(size), path.replace(c.home, "~", 1)))


# ---------------------------------------------------------------- Hidden helpers (not in the list)

RDP_PORT = 3389


def firewall_kind():
    if which("ufw") and unit_state("ufw.service")[0] == "active":
        return "ufw"
    if which("firewall-cmd") and unit_state("firewalld.service")[0] == "active":
        return "firewalld"
    return None


@task("rdp-enable", None, "Turn on Remote Desktop (xrdp)", "", "Moderate")
def t_rdp_enable(c):
    if not which("xrdp"):
        c.log("step", "Installing xrdp")
        pm_install(c, {"apt": ["xrdp"], "dnf": ["xrdp"], "pacman": ["xrdp"], "zypper": ["xrdp"]})
        if c.pm == "pacman" and not which("xrdp"):
            raise TaskError("xrdp is in the AUR on Arch. Install it with your AUR helper, then try again.")
    if c.pm == "apt" and os.path.exists("/etc/group") and re.search(r"^ssl-cert:", read("/etc/group"), re.M):
        c.run(["usermod", "-aG", "ssl-cert", "xrdp"])
    c.must(["systemctl", "enable", "--now", "xrdp.service"])
    fw = firewall_kind()
    if fw == "ufw":
        c.run(["ufw", "allow", "%d/tcp" % RDP_PORT])
    elif fw == "firewalld":
        c.run(["firewall-cmd", "--permanent", "--add-port=%d/tcp" % RDP_PORT])
        c.run(["firewall-cmd", "--reload"])
    else:
        c.log("info", "No active firewall, nothing to open")


@task("rdp-disable", None, "Turn off Remote Desktop (xrdp)", "", "Moderate")
def t_rdp_disable(c):
    if systemd_unit_exists("xrdp.service"):
        c.run(["systemctl", "disable", "--now", "xrdp.service"])
    fw = firewall_kind()
    if fw == "ufw":
        c.run(["ufw", "delete", "allow", "%d/tcp" % RDP_PORT])
    elif fw == "firewalld":
        c.run(["firewall-cmd", "--permanent", "--remove-port=%d/tcp" % RDP_PORT])
        c.run(["firewall-cmd", "--reload"])


@task("rdp-client", None, "Install a Remote Desktop client", "", "Safe")
def t_rdp_client(c):
    pm_install(c, {"apt": ["remmina", "remmina-plugin-rdp"], "dnf": ["remmina"],
                   "pacman": ["remmina", "freerdp"], "zypper": ["remmina"]})


@task("timeshift-install", None, "Install Timeshift", "", "Safe")
def t_timeshift_install(c):
    pm_install(c, {"apt": ["timeshift"], "dnf": ["timeshift"], "pacman": ["timeshift"], "zypper": ["timeshift"]})


PRESETS = {
    "quick": ["tmp", "crash", "thumbs", "browsers", "dns", "ram", "smart"],
    "recommended": ["snapshot", "tmp", "pkgcache", "crash", "journal", "thumbs", "browsers", "pkgrepair", "smart",
                    "trim", "failed", "ram", "dns", "telemetry", "anim", "inotify", "journalcap", "startup"],
    "deep": ["snapshot", "tmp", "pkgcache", "crash", "journal", "thumbs", "browsers", "devcache", "orphans",
             "flatsnap", "trash", "pkgrepair", "trim", "bigdirs"],
    "full": [t["id"] for t in CATALOG if t["risk"] != "Advanced"],
    "none": [],
}


def execute(tasks, ctx):
    """Run tasks in order and report each one through ctx.emit."""
    for t in tasks:
        if ctx.stop.is_set():
            ctx.emit({"t": "done", "id": t["id"], "state": "stopped", "secs": 0})
            continue
        ctx.emit({"t": "start", "id": t["id"]})
        ctx.protect = False
        start = time.time()
        state = "ok"
        try:
            r = t["fn"](ctx)
            if r == "skip":
                state = "skip"
        except Stopped:
            state = "stopped"
        except TaskError as e:
            ctx.log("err", str(e))
            state = "fail"
        except Exception as e:  # keep going with the next step no matter what
            ctx.log("err", "%s: %s" % (type(e).__name__, e))
            state = "fail"
        ctx.emit({"t": "done", "id": t["id"], "state": state, "secs": round(time.time() - start, 1)})


# ------------------------------------------------------------------------------
#  Root helper:  pkexec python3 opc-v7-linux.py --worker ...
#  Reads "stop" on stdin, writes one JSON event per line on stdout.
# ------------------------------------------------------------------------------


def worker_main(argv):
    opts = {}
    it = iter(argv)
    for a in it:
        if a.startswith("--"):
            opts[a[2:]] = next(it, "")
    ids = [i for i in opts.get("ids", "").split(",") if i in TASKS]
    stop = threading.Event()
    lock = threading.Lock()

    def emit(obj):
        with lock:
            try:
                sys.stdout.write(json.dumps(obj) + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, OSError):
                stop.set()

    ctx = Ctx(emit, opts.get("home", "/root"), opts.get("user", "root"), int(opts.get("uid", "0") or 0),
              opts.get("logdir", "/tmp"), stop)

    def watch_stdin():
        for line in sys.stdin:
            if line.strip() == "stop":
                break
        stop.set()
        ctx.kill()

    threading.Thread(target=watch_stdin, daemon=True).start()
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    emit({"t": "hello"})
    execute([TASKS[i] for i in ids], ctx)
    emit({"t": "end"})
    return 0


# ------------------------------------------------------------------------------
#  Settings
# ------------------------------------------------------------------------------

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), APP_ID)
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), APP_ID)
LOG_DIR = os.path.join(STATE_DIR, "logs")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")


def load_settings():
    s = {"selected": PRESETS["recommended"], "recent": [], "last_run": None, "rdp_full": False,
         "rdp_multi": False, "rdp_admin": False, "rdp_user": "", "console": False}
    try:
        with open(SETTINGS_FILE) as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w") as f:
            json.dump(s, f, indent=2)
    except OSError:
        pass


# ------------------------------------------------------------------------------
#  UI
# ------------------------------------------------------------------------------

C = {
    "deep": "#0f0f10", "page": "#141415", "card": "#19191b", "raised": "#232325",
    "text": "#ededed", "sub": "#a1a1a6", "muted": "#85858b",
    "safe": "#4cc38a", "mod": "#d9a13b", "adv": "#e5484d",
}

CSS = """
window.opc, dialog.opc { background-color: #141415; color: #ededed; font-size: 14px; -gtk-icon-style: symbolic;
  font-family: Inter, "Noto Sans", Cantarell, Ubuntu, "DejaVu Sans", sans-serif; }

window.opc headerbar { background-color: #0f0f10; background-image: none; border: none;
  border-bottom: 1px solid alpha(#ededed, 0.08); box-shadow: none; min-height: 44px; padding: 0 8px; }
window.opc headerbar label.brand { font-weight: 600; font-size: 14px; color: #ededed; }
window.opc headerbar label.brand-sub { font-size: 13px; color: #85858b; }
window.opc headerbar button { background: none; border: none; box-shadow: none; color: #a1a1a6;
  min-height: 28px; min-width: 28px; padding: 0; border-radius: 6px; }
window.opc headerbar button:hover { background-color: #232325; color: #ededed; }
window.opc headerbar button.close:hover, window.opc headerbar button.titlebutton.close:hover { background-color: #e5484d; color: #ffffff; }

.sidebar { background-color: #0f0f10; border-right: 1px solid alpha(#ededed, 0.08); }
.side-name { font-size: 16px; font-weight: 600; }
label.side-meta { font-size: 12px; color: #85858b; }
.pill { border-radius: 6px; padding: 4px 8px; border: 1px solid alpha(#ededed, 0.10); background-color: #19191b; }
.pill label { font-size: 12px; font-weight: 500; color: #a1a1a6; }
.pill.root label { color: #d9a13b; }

list.nav { background-color: transparent; }
list.nav row { border-radius: 8px; min-height: 36px; margin-bottom: 2px; padding: 0 12px; color: #a1a1a6;
  background-color: transparent; outline: none; }
list.nav row label { color: #a1a1a6; font-weight: 500; }
list.nav row image { color: #85858b; }
list.nav row:hover { background-color: #19191b; }
list.nav row:focus { box-shadow: inset 0 0 0 1px alpha(#ededed, 0.24); }
list.nav row:selected { background-color: #232325; box-shadow: inset 0 1px 0 alpha(#ffffff, 0.06); }
list.nav row:selected label { color: #ededed; }
list.nav row:selected image { color: #ededed; }

.page { background-color: #141415; }
scrolledwindow, viewport { background-color: transparent; border: none; }
label.h1 { font-size: 30px; font-weight: 500; color: #ededed; }
label.h2 { font-size: 16px; font-weight: 500; color: #ededed; }
label.group { font-size: 13px; font-weight: 500; color: #85858b; }
label.sub { color: #a1a1a6; }
label.muted { color: #85858b; font-size: 13px; }
label.small { font-size: 12px; }
label.mono, textview.mono, entry.mono { font-family: "JetBrains Mono", "Cascadia Mono", "Ubuntu Mono", "DejaVu Sans Mono", monospace; }
label.figure { font-size: 30px; font-weight: 500; color: #ededed; font-feature-settings: "tnum"; }
label.safe { color: #4cc38a; } label.mod { color: #d9a13b; } label.adv { color: #e5484d; }

.card { background-color: #19191b; border: 1px solid alpha(#ededed, 0.08); border-radius: 12px; }
.card.hover:hover { background-color: #1c1c1e; border-color: alpha(#ededed, 0.14); }
.card.on { border-color: alpha(#ededed, 0.22); }
.warn-box { background-color: alpha(#d9a13b, 0.08); border: 1px solid alpha(#d9a13b, 0.25); border-radius: 8px; }
.warn-box label { color: #d9b26a; font-size: 13px; }

button { transition: background-color 150ms cubic-bezier(0.22, 1, 0.36, 1), border-color 150ms cubic-bezier(0.22, 1, 0.36, 1); }
button.primary, button.secondary, button.ghost, button.chip, button.tile {
  background-image: none; box-shadow: none; text-shadow: none; -gtk-icon-shadow: none; outline-color: alpha(#ededed, 0.5); }
button.primary { background-color: #ededed; color: #141415; border: none; border-radius: 8px; padding: 8px 16px;
  box-shadow: inset 0 1px 0 alpha(#ffffff, 0.12); min-height: 20px; }
button.primary label { color: #141415; font-weight: 500; }
button.primary:hover { background-color: #ffffff; }
button.primary:active { background-color: #d4d4d8; }
button.primary:disabled { background-color: #2a2a2d; }
button.primary:disabled label { color: #85858b; }
button.secondary { background-color: #232325; color: #ededed; border: 1px solid alpha(#ededed, 0.08);
  border-radius: 8px; padding: 8px 16px; min-height: 20px; }
button.secondary label { color: #ededed; font-weight: 500; }
button.secondary:hover { background-color: #2a2a2d; border-color: alpha(#ededed, 0.16); }
button.ghost { background-color: transparent; border: none; border-radius: 8px; padding: 6px 8px; color: #a1a1a6; }
button.ghost:hover { background-color: #232325; color: #ededed; }
button.ghost image { color: #a1a1a6; }
button.chip { background-color: transparent; border: 1px solid alpha(#ededed, 0.12); border-radius: 8px;
  padding: 4px 12px; min-height: 20px; }
button.chip label { color: #a1a1a6; font-size: 13px; font-weight: 500; }
button.chip:hover { background-color: #19191b; border-color: alpha(#ededed, 0.22); }
button.chip:hover label { color: #ededed; }
button.tile { background-color: #19191b; border: 1px solid alpha(#ededed, 0.08); border-radius: 12px; padding: 16px; }
button.tile:hover { background-color: #1c1c1e; border-color: alpha(#ededed, 0.16); }
button.tile label.h2 { font-size: 15px; }

entry { background-color: #0f0f10; background-image: none; color: #ededed; border: 1px solid alpha(#ededed, 0.12);
  border-radius: 8px; padding: 6px 12px; min-height: 24px; box-shadow: none; caret-color: #ededed; }
entry:focus { border-color: alpha(#ededed, 0.5); }
entry selection { background-color: alpha(#ededed, 0.25); color: #ededed; }

switch { background-color: #232325; background-image: none; border: 1px solid alpha(#ededed, 0.14);
  border-radius: 12px; min-width: 40px; min-height: 20px; box-shadow: none; color: transparent; font-size: 0; }
switch:checked { background-color: #ededed; border-color: #ededed; }
switch slider { background-color: #85858b; background-image: none; border: none; border-radius: 10px;
  min-width: 16px; min-height: 16px; margin: 2px; box-shadow: none; }
switch:checked slider { background-color: #141415; }
switch image { color: transparent; -gtk-icon-transform: scale(0); }

progressbar trough { background-color: #232325; background-image: none; border: none; border-radius: 2px; min-height: 4px; }
progressbar progress { background-color: #ededed; background-image: none; border: none; border-radius: 2px; min-height: 4px; }
progressbar.warn progress { background-color: #d9a13b; }
progressbar.bad progress { background-color: #e5484d; }

.runbar { background-color: #0f0f10; border-top: 1px solid alpha(#ededed, 0.08); }
.console { background-color: #0b0b0c; border-top: 1px solid alpha(#ededed, 0.08); }
textview.log, textview.log text { background-color: #0b0b0c; color: #a1a1a6; font-size: 12px; }

scrollbar { background-color: transparent; border: none; }
scrollbar slider { background-color: #2f2f33; border-radius: 4px; min-width: 6px; min-height: 6px; border: none; }
scrollbar slider:hover { background-color: #45454b; }

dialog.opc, dialog.opc .dialog-vbox, messagedialog.opc { background-color: #19191b; color: #ededed; }
dialog.opc headerbar, dialog.opc .titlebar { background-color: #19191b; border: none; box-shadow: none; min-height: 0; }
flowboxchild { padding: 0; }
.dot { border-radius: 99px; min-width: 8px; min-height: 8px; }
.dot6 { min-width: 6px; min-height: 6px; }
.d-safe { background-color: #4cc38a; } .d-mod { background-color: #d9a13b; }
.d-adv { background-color: #e5484d; } .d-muted { background-color: #45454b; }
tooltip { background-color: #232325; color: #ededed; border: 1px solid alpha(#ededed, 0.1); }
tooltip label { font-size: 12px; }
"""

# Line icons (lucide shapes, ISC license), written to the cache as SVG so they stay sharp on HiDPI
# and look the same on every distro and icon theme.
ICON_SHAPES = {
    "overview": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>'
                '<rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/>',
    "optimizer": '<path d="M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3M14 2v4M8 10v4M16 18v4"/>',
    "rdp": '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    "about": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
    "play": '<path d="M6 3l14 9-14 9z"/>',
    "refresh": '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8M21 3v5h-5M21 12a9 9 0 0 1-9 9 '
               '9.75 9.75 0 0 1-6.74-2.74L3 16M8 16H3v5"/>',
    "copy": '<rect x="8" y="8" width="14" height="14" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10'
            'c1.1 0 2 .9 2 2"/>',
    "folder": '<path d="M6 14l1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 '
              '0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2"/>',
    "terminal": '<path d="M4 17l6-6-6-6M12 19h8"/>',
}
ICON_TONES = {"muted": "#85858b", "sub": "#a1a1a6", "text": "#ededed", "dark": "#141415"}
ICON_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), APP_ID, "icons")


def setup_icons():
    try:
        os.makedirs(ICON_DIR, exist_ok=True)
        for name, body in ICON_SHAPES.items():
            for tone, col in ICON_TONES.items():
                svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
                       'stroke="%s" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">%s</svg>'
                       % (col, body))
                path = os.path.join(ICON_DIR, "opc-%s-%s.svg" % (name, tone))
                if read(path) != svg:
                    with open(path, "w") as f:
                        f.write(svg)
        Gtk.IconTheme.get_default().append_search_path(ICON_DIR)
    except OSError:
        pass


def icon(name, tone="sub", size=16):
    img = Gtk.Image.new_from_icon_name("opc-%s-%s" % (name, tone), Gtk.IconSize.MENU)
    img.set_pixel_size(size)
    return img

Gtk = Gdk = GLib = Pango = GdkPixbuf = None
DOT_CLASS = {C["safe"]: "d-safe", C["mod"]: "d-mod", C["adv"]: "d-adv", C["muted"]: "d-muted"}


def dot(color, size=8):
    """Small status dot drawn with CSS, so no cairo bindings are needed."""
    eb = Gtk.EventBox()
    eb.set_size_request(size, size)
    eb.set_valign(Gtk.Align.CENTER)
    eb.set_halign(Gtk.Align.CENTER)
    eb.get_style_context().add_class("dot")
    eb.get_style_context().add_class("dot%d" % size)
    set_dot(eb, color)
    return eb


def set_dot(eb, color):
    sc = eb.get_style_context()
    for name in ("d-safe", "d-mod", "d-adv", "d-muted"):
        sc.remove_class(name)
    sc.add_class(DOT_CLASS.get(color, "d-muted"))


def label(text="", cls=(), xalign=0.0, wrap=False, selectable=False):
    lb = Gtk.Label(label=text)
    lb.set_xalign(xalign)
    if wrap:
        lb.set_line_wrap(True)
        lb.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if selectable:
        lb.set_selectable(True)
    for c in ([cls] if isinstance(cls, str) else cls):
        lb.get_style_context().add_class(c)
    return lb


def styled(widget, *classes):
    for c in classes:
        widget.get_style_context().add_class(c)
    return widget


def card(child, pad=20, *extra):
    eb = Gtk.EventBox()
    styled(eb, "card", *extra)
    child.set_margin_top(pad)
    child.set_margin_bottom(pad)
    child.set_margin_start(pad)
    child.set_margin_end(pad)
    eb.add(child)
    return eb


def button(text, kind="secondary", ico=None, tooltip=None):
    b = Gtk.Button()
    styled(b, kind)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    if ico:
        box.pack_start(icon(ico, "dark" if kind == "primary" else "sub"), False, False, 0)
    if text:
        box.pack_start(Gtk.Label(label=text), False, False, 0)
    box.set_halign(Gtk.Align.CENTER)
    b.add(box)
    if tooltip:
        b.set_tooltip_text(tooltip)
    return b


def vbox(spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def hbox(spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)


def margins(w, top=0, end=0, bottom=0, start=0):
    w.set_margin_top(top)
    w.set_margin_end(end)
    w.set_margin_bottom(bottom)
    w.set_margin_start(start)
    return w


class App:
    def __init__(self, page="overview"):
        self.s = load_settings()
        self.user = pwd.getpwuid(os.getuid()).pw_name
        self.home = os.path.expanduser("~")
        self.is_root = os.geteuid() == 0
        self.osr = os_release()
        self.pm = package_manager()
        self.running = False
        self.stop_event = threading.Event()
        self.worker = None
        self.rows = {}
        self.log_lines = []
        self.logfile = None
        self.cpu_prev = None
        self.selected = set(i for i in self.s.get("selected", []) if i in TASKS and TASKS[i]["group"])

        setup_icons()
        prov = Gtk.CssProvider()
        prov.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)

        self.win = Gtk.Window(title="OPC V7")
        styled(self.win, "opc")
        self.win.set_default_size(1240, 820)
        self.win.set_size_request(980, 640)
        logo = os.path.join(HERE, "opc-v7.png")
        if os.path.exists(logo):
            try:
                self.win.set_icon_from_file(logo)
            except GLib.Error:
                pass
        self.win.connect("delete-event", self.on_close)

        hb = Gtk.HeaderBar()
        hb.set_show_close_button(True)
        tb = hbox(8)
        tb.pack_start(label("OPC V7", "brand"), False, False, 0)
        tb.pack_start(label("Optimal Performance Cleaner for Linux", "brand-sub"), False, False, 0)
        hb.set_custom_title(Gtk.Box())
        hb.pack_start(margins(tb, start=8))
        self.win.set_titlebar(hb)

        root = vbox()
        main = hbox()
        main.pack_start(self.build_sidebar(), False, False, 0)
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(160)
        styled(self.stack, "page")
        self.stack.add_named(self.build_overview(), "overview")
        self.stack.add_named(self.build_optimizer(), "optimizer")
        self.stack.add_named(self.build_rdp(), "rdp")
        self.stack.add_named(self.build_about(), "about")
        main.pack_start(self.stack, True, True, 0)
        root.pack_start(main, True, True, 0)
        root.pack_start(self.build_runbar(), False, False, 0)
        root.pack_start(self.build_console(), False, False, 0)
        self.win.add(root)
        self.win.show_all()
        self.console_rev.set_reveal_child(bool(self.s.get("console")))
        self.btn_stop.hide()
        self.refresh_sel()
        self.update_overview()
        self.tick_stats()
        GLib.timeout_add(1500, self.tick_stats)
        GLib.timeout_add_seconds(20, self.tick_slow)
        threading.Thread(target=self.refresh_rdp_bg, daemon=True).start()
        if page in self.nav_rows:
            self.go(page)

    # ---------------------------------------------------------------- sidebar
    def build_sidebar(self):
        side = vbox()
        styled(side, "sidebar")
        side.set_size_request(240, -1)
        top = margins(vbox(), 24, 16, 0, 16)
        brand = hbox(12)
        logo = os.path.join(HERE, "opc-v7.png")
        if os.path.exists(logo):
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(logo, 40, 40, True)
            brand.pack_start(Gtk.Image.new_from_pixbuf(pb), False, False, 0)
        names = vbox(2)
        names.set_valign(Gtk.Align.CENTER)
        names.pack_start(label("OPC V7", "side-name"), False, False, 0)
        names.pack_start(label("Version %s for Linux" % APP_VERSION, "side-meta"), False, False, 0)
        brand.pack_start(names, False, False, 0)
        top.pack_start(brand, False, False, 0)

        pill = hbox(8)
        if self.is_root:
            pill.pack_start(dot(C["mod"], 6), False, False, 0)
            pill.pack_start(label("Running as root"), False, False, 0)
            pe = card(pill, 0, "pill", "root")
        else:
            pill.pack_start(dot(C["safe"], 6), False, False, 0)
            pill.pack_start(label("Asks for admin once per run"), False, False, 0)
            pe = card(pill, 0, "pill")
        margins(pill, 4, 8, 4, 8)
        pe.set_halign(Gtk.Align.START)
        top.pack_start(margins(pe, 16), False, False, 0)
        side.pack_start(top, False, False, 0)

        nav = Gtk.ListBox()
        styled(nav, "nav")
        nav.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.nav_rows = {}
        for key, text in (("overview", "Overview"), ("optimizer", "Optimizer"), ("rdp", "Remote Desktop"),
                          ("about", "About")):
            row = Gtk.ListBoxRow()
            b = hbox(10)
            row.img = icon(key, "muted")
            b.pack_start(row.img, False, False, 0)
            b.pack_start(label(text), False, False, 0)
            row.add(b)
            row.key = key
            nav.add(row)
            self.nav_rows[key] = row
        def on_nav(lb, row):
            for r in self.nav_rows.values():
                r.img.set_from_icon_name("opc-%s-%s" % (r.key, "text" if r is row else "muted"), Gtk.IconSize.MENU)
                r.img.set_pixel_size(16)
            if row and hasattr(self, "stack"):
                self.stack.set_visible_child_name(row.key)
        nav.connect("row-selected", on_nav)
        nav.select_row(self.nav_rows["overview"])
        self.nav = nav
        self.nav = nav
        side.pack_start(margins(nav, 24, 12, 0, 12), False, False, 0)

        foot = margins(vbox(4), 0, 16, 20, 16)
        foot.set_valign(Gtk.Align.END)
        distro = self.osr.get("PRETTY_NAME", "Linux")
        foot.pack_start(label(distro, "side-meta", wrap=True), False, False, 0)
        foot.pack_start(label("Packages: %s" % (self.pm or "unknown"), "side-meta"), False, False, 0)
        side.pack_end(foot, False, False, 0)
        return side

    def go(self, key):
        self.nav.select_row(self.nav_rows[key])
        self.nav_rows[key].grab_focus()

    # ---------------------------------------------------------------- overview
    def page_scroller(self, child):
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        margins(child, 32, 32, 32, 32)
        sw.add(child)
        return sw

    def stat_card(self, title):
        box = vbox()
        box.pack_start(label(title, "muted"), False, False, 0)
        val = label("--", "figure")
        sub = label("", ("muted", "small"))
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        box.pack_start(margins(val, 8), False, False, 0)
        box.pack_start(margins(sub, 4, 0, 12), False, False, 0)
        bar = Gtk.ProgressBar()
        box.pack_start(bar, False, False, 0)
        return card(box, 20), val, sub, bar

    def build_overview(self):
        page = vbox()
        head = vbox(4)
        self.ov_title = label(socket.gethostname(), "h1")
        self.ov_sys = label("", "sub", wrap=True)
        self.ov_last = label("", "muted", wrap=True)
        head.pack_start(self.ov_title, False, False, 0)
        head.pack_start(margins(self.ov_sys, 4), False, False, 0)
        head.pack_start(margins(self.ov_last, 4), False, False, 0)
        page.pack_start(head, False, False, 0)

        grid = Gtk.Grid(column_spacing=16, row_spacing=16, column_homogeneous=True)
        c1, self.cpu_v, self.cpu_s, self.cpu_b = self.stat_card("Processor")
        c2, self.mem_v, self.mem_s, self.mem_b = self.stat_card("Memory")
        c3, self.disk_v, self.disk_s, self.disk_b = self.stat_card("System drive")
        c4, self.up_v, self.up_s, self.up_b = self.stat_card("Uptime")
        self.up_b.set_no_show_all(True)
        self.up_b.hide()
        for i, cw in enumerate((c1, c2, c3, c4)):
            grid.attach(cw, i, 0, 1, 1)
        page.pack_start(margins(grid, 32), False, False, 0)

        cols = hbox(16)
        cols.set_homogeneous(True)
        left = vbox()
        left.pack_start(label("Run something", "h2"), False, False, 0)
        tiles = Gtk.Grid(column_spacing=12, row_spacing=12, column_homogeneous=True)
        defs = (("Quick clean", "Temp files, caches, DNS and RAM. About a minute.", lambda b: self.run_preset("quick")),
                ("Recommended", "Snapshot first, then safe cleanup, repair and tuning.",
                 lambda b: self.run_preset("recommended")),
                ("Full tune-up", "Every Safe and Moderate step. Takes a while.", lambda b: self.run_preset("full")),
                ("Snapshots", "Open Timeshift to roll back a change", lambda b: self.open_snapshots()))
        for i, (t, d, cb) in enumerate(defs):
            b = Gtk.Button()
            styled(b, "tile")
            inner = vbox(4)
            inner.pack_start(label(t, "h2"), False, False, 0)
            inner.pack_start(label(d, ("muted", "small"), wrap=True), False, False, 0)
            b.add(inner)
            b.connect("clicked", cb)
            tiles.attach(b, i % 2, i // 2, 1, 1)
        left.pack_start(margins(tiles, 12), False, False, 0)
        cols.pack_start(left, True, True, 0)

        right = vbox()
        right.pack_start(label("Drives", "h2"), False, False, 0)
        self.drives_box = vbox(16)
        right.pack_start(margins(card(self.drives_box, 20), 12), False, False, 0)
        cols.pack_start(right, True, True, 0)
        page.pack_start(margins(cols, 32), False, False, 0)
        return self.page_scroller(page)

    def update_overview(self):
        osr = self.osr
        kernel = os.uname().release
        desk = os.environ.get("XDG_CURRENT_DESKTOP", "").replace(":", " / ")
        cpu = ""
        m = re.search(r"model name\s*:\s*(.+)", read("/proc/cpuinfo"))
        if m:
            cpu = re.sub(r"\s+", " ", m.group(1)).strip()
        self.cpu_name = cpu
        parts = [osr.get("PRETTY_NAME", "Linux"), "kernel " + kernel]
        if desk:
            parts.append(desk)
        self.ov_sys.set_text(", ".join(parts))
        lr = self.s.get("last_run")
        if lr:
            self.ov_last.set_text("Last run: %s on %s, %s" % (lr.get("title", ""), lr.get("when", ""), lr.get("result", "")))
        else:
            self.ov_last.set_text("No runs yet. Recommended is a good first one.")
        for ch in self.drives_box.get_children():
            self.drives_box.remove(ch)
        for mnt, dev, used, total in self.list_drives():
            row = vbox(8)
            top = hbox(8)
            top.pack_start(label(mnt, "mono"), False, False, 0)
            top.pack_start(label(dev, ("muted", "small", "mono")), False, False, 0)
            pct = used / float(total) if total else 0
            top.pack_end(label("%s free of %s" % (human(total - used), human(total)), ("muted", "small")), False, False, 0)
            row.pack_start(top, False, False, 0)
            bar = Gtk.ProgressBar()
            bar.set_fraction(pct)
            if pct > 0.95:
                styled(bar, "bad")
            elif pct > 0.85:
                styled(bar, "warn")
            row.pack_start(bar, False, False, 0)
            self.drives_box.pack_start(row, False, False, 0)
        self.drives_box.show_all()

    def list_drives(self):
        real = {"ext4", "ext3", "ext2", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk",
                "zfs", "bcachefs", "jfs", "reiserfs"}
        seen = set()
        out = []
        for line in read("/proc/self/mounts").splitlines():
            p = line.split()
            if len(p) < 3 or p[2] not in real:
                continue
            dev, mnt = p[0], p[1].replace("\\040", " ")
            if mnt.startswith(("/snap", "/var/lib/snapd", "/run/credentials", "/boot")) or dev in seen:
                continue
            try:
                st = os.statvfs(mnt)
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            if total < 256 * 1024 * 1024:
                continue
            seen.add(dev)
            out.append((mnt, os.path.basename(dev), total - st.f_bavail * st.f_frsize, total))
        out.sort(key=lambda x: (x[0] != "/", x[0]))
        return out[:8]

    def tick_stats(self):
        try:
            f = [int(x) for x in read("/proc/stat").splitlines()[0].split()[1:]]
            idle, total = f[3] + f[4], sum(f)
            if self.cpu_prev:
                di, dt = idle - self.cpu_prev[0], total - self.cpu_prev[1]
                pct = 0 if dt <= 0 else max(0.0, min(1.0, 1 - di / float(dt)))
                self.cpu_v.set_text("%d%%" % round(pct * 100))
                self.cpu_b.set_fraction(pct)
            self.cpu_prev = (idle, total)
            self.cpu_s.set_text("%s, %d threads" % (self.cpu_name or "CPU", os.cpu_count() or 1))
            mi = read("/proc/meminfo")
            g = lambda k: int(re.search(k + r":\s+(\d+)", mi).group(1)) * 1024
            tot, av = g("MemTotal"), g("MemAvailable")
            self.mem_v.set_text("%d%%" % round((tot - av) * 100.0 / tot))
            self.mem_s.set_text("%s used of %s" % (human(tot - av), human(tot)))
            self.mem_b.set_fraction((tot - av) / float(tot))
            st = os.statvfs("/")
            t, fr = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
            self.disk_v.set_text("%d%%" % round((t - fr) * 100.0 / t))
            self.disk_s.set_text("%s free of %s" % (human(fr), human(t)))
            self.disk_b.set_fraction((t - fr) / float(t))
            up = float(read("/proc/uptime").split()[0])
            d, h, mnt = int(up // 86400), int(up % 86400 // 3600), int(up % 3600 // 60)
            self.up_v.set_text(("%dd %dh" % (d, h)) if d else ("%dh %dm" % (h, mnt)))
            boot = datetime.datetime.now() - datetime.timedelta(seconds=up)
            self.up_s.set_text("Since %s" % boot.strftime("%a %d %b, %H:%M"))
        except Exception:
            pass
        return True

    def tick_slow(self):
        if not self.running:
            self.update_overview()
        return True

    # ---------------------------------------------------------------- optimizer
    def build_optimizer(self):
        page = vbox()
        head = hbox(16)
        titles = vbox(4)
        titles.pack_start(label("Optimizer", "h1"), False, False, 0)
        titles.pack_start(label("Pick the steps to run. Each one says exactly what it changes.", "sub"), False, False, 0)
        head.pack_start(titles, True, True, 0)
        self.sel_count = label("", "sub")
        self.sel_count.set_valign(Gtk.Align.CENTER)
        self.btn_run = button("Run selected", "primary", "play")
        self.btn_run.set_valign(Gtk.Align.CENTER)
        self.btn_run.connect("clicked", lambda b: self.run_selected())
        head.pack_end(self.btn_run, False, False, 0)
        head.pack_end(self.sel_count, False, False, 0)
        page.pack_start(margins(head, 32, 32, 0, 32), False, False, 0)

        chips = Gtk.FlowBox()
        chips.set_selection_mode(Gtk.SelectionMode.NONE)
        chips.set_max_children_per_line(10)
        chips.set_column_spacing(8)
        chips.set_row_spacing(8)
        chips.set_homogeneous(False)
        for key, text in (("quick", "Quick clean"), ("recommended", "Recommended"), ("deep", "Deep clean"),
                          ("full", "Full tune-up"), ("none", "Clear")):
            b = button(text, "chip")
            b.connect("clicked", lambda w, k=key: self.apply_preset(k))
            chips.add(b)
        legend = hbox(16)
        for name, col in (("Safe", C["safe"]), ("Moderate", C["mod"]), ("Advanced", C["adv"])):
            it = hbox(8)
            it.pack_start(dot(col), False, False, 0)
            it.pack_start(label(name, ("muted", "small")), False, False, 0)
            legend.pack_start(it, False, False, 0)
        bar = hbox(16)
        bar.pack_start(chips, True, True, 0)
        legend.set_valign(Gtk.Align.CENTER)
        bar.pack_end(legend, False, False, 0)
        page.pack_start(margins(bar, 20, 32, 8, 32), False, False, 0)

        lst = vbox()
        last_group = None
        for t in CATALOG:
            if t["group"] != last_group:
                lst.pack_start(margins(label(t["group"], "group"), 0 if last_group is None else 24, 0, 8, 4),
                               False, False, 0)
                last_group = t["group"]
            lst.pack_start(margins(self.task_row(t), 0, 0, 8), False, False, 0)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.add(margins(lst, 16, 32, 32, 32))
        page.pack_start(sw, True, True, 0)
        return page

    def task_row(self, t):
        row = hbox(16)
        sw = Gtk.Switch()
        sw.set_valign(Gtk.Align.START)
        sw.set_active(t["id"] in self.selected)
        row.pack_start(margins(sw, 2), False, False, 0)
        text = vbox(4)
        top = hbox(12)
        top.pack_start(label(t["name"], "h2"), False, False, 0)
        risk = hbox(8)
        risk.pack_start(dot(C[{"Safe": "safe", "Moderate": "mod", "Advanced": "adv"}[t["risk"]]]), False, False, 0)
        risk.pack_start(label(t["risk"], ("muted", "small")), False, False, 0)
        top.pack_start(risk, False, False, 0)
        for flag in t["flags"]:
            top.pack_start(label({"Slow": "Slow", "Reboot": "Needs restart"}[flag], ("muted", "small", "mono")),
                           False, False, 0)
        if not t["root"]:
            top.pack_start(label("No password", ("muted", "small", "mono")), False, False, 0)
        text.pack_start(top, False, False, 0)
        text.pack_start(label(t["desc"], ("sub",), wrap=True), False, False, 0)
        row.pack_start(text, True, True, 0)
        status = label("", ("muted", "small"))
        status.set_valign(Gtk.Align.START)
        status.set_width_chars(10)
        status.set_xalign(1.0)
        row.pack_end(margins(status, 2), False, False, 0)
        c = card(row, 16, "hover")
        if t["id"] in self.selected:
            styled(c, "on")

        def toggled(s, _p):
            if s.get_active():
                self.selected.add(t["id"])
                c.get_style_context().add_class("on")
            else:
                self.selected.discard(t["id"])
                c.get_style_context().remove_class("on")
            self.refresh_sel()
        sw.connect("notify::active", toggled)

        def clicked(w, ev):
            if ev.button != 1 or self.running:
                return False
            pos = sw.translate_coordinates(c, 0, 0)
            a = sw.get_allocation()
            if pos and pos[0] - 4 <= ev.x <= pos[0] + a.width + 4 and pos[1] - 4 <= ev.y <= pos[1] + a.height + 4:
                return False  # the switch handles its own click
            sw.set_active(not sw.get_active())
            return False
        c.connect("button-release-event", clicked)
        self.rows[t["id"]] = {"switch": sw, "status": status, "card": c}
        return c

    def refresh_sel(self):
        n = len(self.selected)
        adv = sum(1 for i in self.selected if TASKS[i]["risk"] == "Advanced")
        txt = "%d selected" % n
        if adv:
            txt += ", %d advanced" % adv
        self.sel_count.set_text(txt)
        self.btn_run.set_sensitive(n > 0 and not self.running)
        self.s["selected"] = sorted(self.selected)
        save_settings(self.s)

    def apply_preset(self, key):
        if self.running:
            return
        ids = set(PRESETS[key])
        for tid, r in self.rows.items():
            r["switch"].set_active(tid in ids)

    def set_status(self, tid, state):
        r = self.rows.get(tid)
        if not r:
            return
        txt, cls = {"queued": ("Queued", None), "running": ("Running", None), "ok": ("Done", "safe"),
                    "fail": ("Failed", "adv"), "skip": ("Skipped", "mod"), "stopped": ("Stopped", "mod"),
                    "": ("", None)}[state]
        lb = r["status"]
        for k in ("safe", "adv", "mod"):
            lb.get_style_context().remove_class(k)
        if cls:
            lb.get_style_context().add_class(cls)
        lb.set_text(txt)

    # ---------------------------------------------------------------- remote desktop
    def status_row(self, grid, i, text):
        d = dot(C["muted"])
        lb = label(text)
        grid.attach(d, 0, i, 1, 1)
        grid.attach(lb, 1, i, 1, 1)
        return d, lb

    def build_rdp(self):
        page = vbox()
        page.pack_start(label("Remote Desktop", "h1"), False, False, 0)
        page.pack_start(margins(label("Let other computers sign in to this one with xrdp, or connect out to a "
                                      "Windows or Linux PC", "sub", wrap=True), 4), False, False, 0)
        cols = hbox(16)
        cols.set_homogeneous(True)

        # server
        sv = vbox()
        h = hbox()
        hv = vbox(4)
        hv.pack_start(label("This computer as a server", "h2"), False, False, 0)
        hv.pack_start(label("Uses xrdp, so Windows Remote Desktop Connection, Remmina or the Microsoft app can sign "
                            "in here", ("muted",), wrap=True), False, False, 0)
        h.pack_start(hv, True, True, 0)
        rb = button("", "ghost", "refresh", "Refresh status")
        rb.set_valign(Gtk.Align.START)
        rb.connect("clicked", lambda b: threading.Thread(target=self.refresh_rdp_bg, daemon=True).start())
        h.pack_end(rb, False, False, 0)
        sv.pack_start(h, False, False, 0)
        g = Gtk.Grid(column_spacing=12, row_spacing=12)
        self.r_xrdp = self.status_row(g, 0, "xrdp: checking")
        self.r_port = self.status_row(g, 1, "Port %d" % RDP_PORT)
        self.r_fw = self.status_row(g, 2, "Firewall")
        self.r_ssh = self.status_row(g, 3, "SSH server")
        sv.pack_start(margins(g, 20), False, False, 0)
        sv.pack_start(margins(label("Addresses", "muted"), 20, 0, 8), False, False, 0)
        self.ips = Gtk.Entry()
        styled(self.ips, "mono")
        self.ips.set_editable(False)
        sv.pack_start(self.ips, False, False, 0)
        warn = vbox()
        warn.pack_start(label("Sign out on this computer before you connect to the same account over xrdp, or the "
                              "remote session closes right after login.", (), wrap=True), False, False, 0)
        wb = Gtk.EventBox()
        styled(wb, "warn-box")
        wb.add(margins(warn, 12, 12, 12, 12))
        sv.pack_start(margins(wb, 16), False, False, 0)
        acts = hbox(8)
        self.btn_rdp_on = button("Enable Remote Desktop", "primary")
        self.btn_rdp_on.connect("clicked", lambda b: self.start_run([TASKS["rdp-enable"]], "Enable Remote Desktop",
                                                                    after=self.after_rdp))
        self.btn_rdp_off = button("Disable", "secondary")
        self.btn_rdp_off.connect("clicked", lambda b: self.start_run([TASKS["rdp-disable"]], "Disable Remote Desktop",
                                                                     after=self.after_rdp))
        acts.pack_start(self.btn_rdp_on, False, False, 0)
        acts.pack_start(self.btn_rdp_off, False, False, 0)
        if which("gnome-control-center"):
            gs = button("GNOME sharing settings", "secondary")
            gs.connect("clicked", lambda b: self.spawn(["gnome-control-center", "system"]))
            acts.pack_start(gs, False, False, 0)
        sv.pack_start(margins(acts, 20), False, False, 0)
        cols.pack_start(card(sv, 24), True, True, 0)

        # client
        cl = vbox()
        cl.pack_start(label("Connect to another computer", "h2"), False, False, 0)
        cl.pack_start(margins(label("Opens the session in FreeRDP or Remmina, whichever is installed",
                                    ("muted",), wrap=True), 4), False, False, 0)
        fg = Gtk.Grid(column_spacing=12, row_spacing=8)
        fg.attach(label("Computer name or IP", "muted"), 0, 0, 1, 1)
        fg.attach(label("Port", "muted"), 1, 0, 1, 1)
        self.e_host = Gtk.Entry()
        self.e_host.set_hexpand(True)
        self.e_host.connect("activate", lambda e: self.connect_rdp())
        self.e_port = Gtk.Entry()
        self.e_port.set_text(str(RDP_PORT))
        self.e_port.set_width_chars(6)
        fg.attach(self.e_host, 0, 1, 1, 1)
        fg.attach(self.e_port, 1, 1, 1, 1)
        fg.attach(label("User name (optional)", "muted"), 0, 2, 2, 1)
        self.e_user = Gtk.Entry()
        self.e_user.set_text(self.s.get("rdp_user", ""))
        fg.attach(self.e_user, 0, 3, 2, 1)
        cl.pack_start(margins(fg, 20), False, False, 0)
        self.recent_box = hbox(8)
        self.recent_box.set_no_show_all(True)
        cl.pack_start(margins(self.recent_box, 12), False, False, 0)
        opts = vbox(12)
        self.sw_full = self.switch_line(opts, "Full screen", self.s.get("rdp_full"))
        self.sw_multi = self.switch_line(opts, "Use all my monitors", self.s.get("rdp_multi"))
        self.sw_admin = self.switch_line(opts, "Admin session (/admin)", self.s.get("rdp_admin"))
        cl.pack_start(margins(opts, 20), False, False, 0)
        ca = hbox(8)
        bc = button("Connect", "primary")
        bc.connect("clicked", lambda b: self.connect_rdp())
        self.btn_test = button("Test port", "secondary")
        self.btn_test.connect("clicked", lambda b: self.test_port())
        ca.pack_start(bc, False, False, 0)
        ca.pack_start(self.btn_test, False, False, 0)
        if not self.rdp_client()[0]:
            bi = button("Install Remmina", "secondary")
            bi.connect("clicked", lambda b: self.start_run([TASKS["rdp-client"]], "Install Remote Desktop client"))
            ca.pack_start(bi, False, False, 0)
        cl.pack_start(margins(ca, 20), False, False, 0)
        self.client_msg = label("", ("muted",), wrap=True)
        cl.pack_start(margins(self.client_msg, 12), False, False, 0)
        cols.pack_start(card(cl, 24), True, True, 0)
        cols.set_valign(Gtk.Align.START)
        page.pack_start(margins(cols, 32), False, False, 0)
        self.update_recent()
        return self.page_scroller(page)

    def switch_line(self, box, text, on):
        r = hbox(12)
        sw = Gtk.Switch()
        sw.set_active(bool(on))
        r.pack_start(sw, False, False, 0)
        r.pack_start(label(text), False, False, 0)
        box.pack_start(r, False, False, 0)
        return sw

    def refresh_rdp_bg(self):
        xrdp_inst = bool(which("xrdp"))
        act, en = unit_state("xrdp.service") if xrdp_inst else ("inactive", "not installed")
        listening = False
        try:
            out = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True, timeout=5).stdout
            listening = bool(re.search(r":%d\s" % RDP_PORT, out))
        except Exception:
            pass
        fw = firewall_kind()
        ssh = any(unit_state(u)[0] == "active" for u in ("ssh.service", "sshd.service"))
        ips = []
        try:
            if not which("ip"):
                raise OSError("no ip command")
            out = subprocess.run(["ip", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True,
                                 timeout=5).stdout
            for line in out.splitlines():
                p = line.split()
                if len(p) > 3 and p[2] in ("inet", "inet6"):
                    ips.append("%s %s" % (p[1], p[3].split("/")[0]))
        except Exception:
            pass
        GLib.idle_add(self.apply_rdp, xrdp_inst, act, en, listening, fw, ssh, ips)

    def apply_rdp(self, inst, act, en, listening, fw, ssh, ips):
        d, lb = self.r_xrdp
        if not inst:
            set_dot(d, C["muted"])
            lb.set_text("xrdp is not installed. Enable installs it.")
        else:
            set_dot(d, C["safe"] if act == "active" else C["adv"])
            lb.set_text("xrdp is %s, %s at startup" % ("running" if act == "active" else "stopped",
                                                        "starts" if en == "enabled" else "does not start"))
        d, lb = self.r_port
        set_dot(d, C["safe"] if listening else C["muted"])
        lb.set_text("Port %d is %s" % (RDP_PORT, "listening" if listening else "closed"))
        d, lb = self.r_fw
        if fw:
            set_dot(d, C["mod"])
            lb.set_text("%s is active. Enable opens port %d, Disable closes it." % (fw, RDP_PORT))
        else:
            set_dot(d, C["muted"])
            lb.set_text("No active firewall (ufw or firewalld)")
        d, lb = self.r_ssh
        set_dot(d, C["safe"] if ssh else C["muted"])
        lb.set_text("SSH server is %s" % ("running" if ssh else "off"))
        self.ips.set_text(", ".join(ips) or "No network address")
        return False

    def after_rdp(self):
        threading.Thread(target=self.refresh_rdp_bg, daemon=True).start()

    def rdp_client(self):
        for exe in ("sdl-freerdp3", "sdl-freerdp", "xfreerdp3", "xfreerdp"):
            if which(exe):
                return exe, "freerdp"
        if which("remmina"):
            return "remmina", "remmina"
        if which("flatpak") and "org.remmina.Remmina" in subprocess.run(
                ["flatpak", "list", "--app", "--columns=application"], capture_output=True, text=True).stdout:
            return "flatpak", "remmina-flatpak"
        return None, None

    def target(self):
        h = self.e_host.get_text().strip()
        p = self.e_port.get_text().strip()
        if not h:
            self.msg("Type the IP address or name of the computer to connect to.", "mod")
            return None
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-_:]*$", h):
            self.msg("That does not look like an IP address or host name.", "adv")
            return None
        if not p.isdigit() or not 1 <= int(p) <= 65535:
            self.msg("Port must be a number from 1 to 65535.", "adv")
            return None
        return h, int(p)

    def msg(self, text, cls=None):
        sc = self.client_msg.get_style_context()
        for k in ("safe", "mod", "adv"):
            sc.remove_class(k)
        if cls:
            sc.add_class(cls)
        self.client_msg.set_text(text)

    def connect_rdp(self):
        t = self.target()
        if not t:
            return
        host, port = t
        user = self.e_user.get_text().strip()
        exe, kind = self.rdp_client()
        if not exe:
            self.msg("No Remote Desktop client found. Click Install Remmina, or install freerdp3-sdl.", "mod")
            return
        addr = host if port == RDP_PORT else "%s:%d" % (host, port)
        if kind == "freerdp":
            args = [exe, "/v:" + addr, "/cert:tofu", "/dynamic-resolution", "+clipboard"]
            if user:
                args.append("/u:" + user)
            if self.sw_full.get_active():
                args.append("/f")
            if self.sw_multi.get_active():
                args.append("/multimon")
            if self.sw_admin.get_active():
                args.append("/admin")
            if exe.startswith("xfreerdp"):
                term = which("x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal", "xterm")
                if term:
                    args = [term, "--", ] + args if os.path.basename(term) == "gnome-terminal" else [term, "-e"] + args
            ok = self.spawn(args)
        else:
            uri = "rdp://%s%s" % ((user + "@") if user else "", addr)
            ok = self.spawn(["remmina", "-c", uri] if kind == "remmina" else
                            ["flatpak", "run", "org.remmina.Remmina", "-c", uri])
        if ok:
            note = "" if kind == "freerdp" else " Full screen and monitor options are set inside Remmina."
            self.msg("Opening %s in %s. Sign in with an account on that computer.%s" % (addr, os.path.basename(exe), note))
            rec = [addr] + [r for r in self.s.get("recent", []) if r != addr]
            self.s.update({"recent": rec[:6], "rdp_full": self.sw_full.get_active(), "rdp_user": user,
                           "rdp_multi": self.sw_multi.get_active(), "rdp_admin": self.sw_admin.get_active()})
            save_settings(self.s)
            self.update_recent()

    def update_recent(self):
        for ch in self.recent_box.get_children():
            self.recent_box.remove(ch)
        rec = self.s.get("recent", [])
        if rec:
            self.recent_box.pack_start(label("Recent", ("muted", "small")), False, False, 0)
        for r in rec:
            b = button(r, "chip")
            b.connect("clicked", lambda w, v=r: self.pick_recent(v))
            self.recent_box.pack_start(b, False, False, 0)
        if rec:
            self.recent_box.show_all()
        else:
            self.recent_box.hide()

    def pick_recent(self, v):
        m = re.match(r"^(.+):(\d+)$", v)
        self.e_host.set_text(m.group(1) if m else v)
        self.e_port.set_text(m.group(2) if m else str(RDP_PORT))

    def test_port(self):
        t = self.target()
        if not t:
            return
        self.btn_test.set_sensitive(False)
        self.msg("Testing %s:%d" % t)

        def probe():
            try:
                with socket.create_connection(t, timeout=4):
                    pass
                res = ("Port %d on %s is open. Ready to connect." % (t[1], t[0]), "safe")
            except socket.timeout:
                res = ("No answer from %s:%d within 4 seconds. Check the address, that Remote Desktop is on "
                       "there, and the firewall." % t, "adv")
            except OSError as e:
                res = ("Cannot reach %s:%d. %s" % (t[0], t[1], e.strerror or e), "adv")
            GLib.idle_add(lambda: (self.msg(*res), self.btn_test.set_sensitive(True), False)[-1])
        threading.Thread(target=probe, daemon=True).start()

    # ---------------------------------------------------------------- about
    def build_about(self):
        page = vbox()
        page.pack_start(label("About", "h1"), False, False, 0)
        body = vbox(12)
        body.pack_start(label("OPC V7 for Linux", "h2"), False, False, 0)
        body.pack_start(label(
            "The Linux edition of OPC V7, the Optimal Performance Cleaner by Bradley Williams. It brings the OptiCore "
            "v2 and OPC V6 cleanup ideas and the RDP Toolkit to Linux, rebuilt for how Linux works: package managers, "
            "systemd, snapshots and xrdp.", "sub", wrap=True), False, False, 0)
        body.pack_start(label(
            "The window runs as you. Steps that need root go to one helper started with pkexec, so your desktop asks "
            "for your password once per run. Steps marked No password never leave your account.", "sub", wrap=True),
            False, False, 0)
        body.pack_start(margins(label("Files", "muted"), 8), False, False, 0)
        body.pack_start(label("Logs      %s\nSettings  %s\nTweaks    /etc/sysctl.d/90-opc-v7.conf and other "
                              "*opc-v7* files under /etc" % (LOG_DIR, SETTINGS_FILE), ("mono", "small", "sub"),
                              selectable=True), False, False, 0)
        acts = hbox(8)
        b1 = button("Open logs folder", "secondary")
        b1.connect("clicked", lambda b: self.open_logs())
        b2 = button("Open snapshots", "secondary")
        b2.connect("clicked", lambda b: self.open_snapshots())
        acts.pack_start(b1, False, False, 0)
        acts.pack_start(b2, False, False, 0)
        body.pack_start(margins(acts, 8), False, False, 0)
        body.pack_start(margins(label("Perpetual Free License. Free to use, share and distribute, forever. Provided as "
                                      "is, without warranty. Copyright (c) Bradley Williams.", "muted", wrap=True), 16),
                        False, False, 0)
        page.pack_start(margins(card(body, 24), 24), False, False, 0)
        page.set_size_request(-1, -1)
        wrap = hbox()
        page.set_hexpand(False)
        wrap.pack_start(page, True, True, 0)
        return self.page_scroller(wrap)

    # ---------------------------------------------------------------- run bar + console
    def build_runbar(self):
        bar = hbox(12)
        self.run_dot = dot(C["safe"])
        bar.pack_start(self.run_dot, False, False, 0)
        tx = vbox(2)
        self.run_title = label("Ready", "h2")
        self.run_title.get_style_context().add_class("small")
        self.run_sub = label("Nothing running", ("muted", "small"))
        self.run_sub.set_ellipsize(Pango.EllipsizeMode.END)
        tx.pack_start(self.run_title, False, False, 0)
        tx.pack_start(self.run_sub, False, False, 0)
        bar.pack_start(tx, True, True, 0)
        self.run_prog = Gtk.ProgressBar()
        self.run_prog.set_size_request(220, -1)
        self.run_prog.set_valign(Gtk.Align.CENTER)
        bar.pack_start(self.run_prog, False, False, 4)
        self.btn_stop = button("Stop", "secondary")
        self.btn_stop.connect("clicked", lambda b: self.stop_run())
        bar.pack_start(self.btn_stop, False, False, 0)
        for ico, tip, cb in (("copy", "Copy log", self.copy_log), ("folder", "Open logs folder", self.open_logs),
                             ("terminal", "Show or hide the console", self.toggle_console)):
            b = button(None, "ghost", ico, tip)
            b.connect("clicked", lambda w, f=cb: f())
            bar.pack_start(b, False, False, 0)
        styled(bar, "runbar")
        eb = Gtk.EventBox()
        styled(eb, "runbar")
        eb.add(margins(bar, 12, 16, 12, 24))
        return eb

    def build_console(self):
        self.console_rev = Gtk.Revealer()
        self.console_rev.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.console_rev.set_transition_duration(200)
        self.buf = Gtk.TextBuffer()
        for name, col in (("out", C["muted"]), ("cmd", C["sub"]), ("info", C["sub"]), ("ok", C["safe"]),
                          ("warn", C["mod"]), ("err", C["adv"]), ("step", C["text"]), ("time", "#5c5c61")):
            self.buf.create_tag(name, foreground=col)
        tv = Gtk.TextView(buffer=self.buf)
        tv.set_editable(False)
        tv.set_cursor_visible(False)
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_left_margin(24)
        tv.set_right_margin(16)
        tv.set_top_margin(8)
        tv.set_bottom_margin(8)
        styled(tv, "log", "mono")
        self.tv = tv
        sw = Gtk.ScrolledWindow()
        sw.set_size_request(-1, 220)
        sw.add(tv)
        styled(sw, "console")
        self.console_rev.add(sw)
        return self.console_rev

    def toggle_console(self, force=None):
        on = (not self.console_rev.get_reveal_child()) if force is None else force
        self.console_rev.set_reveal_child(on)
        self.s["console"] = on
        save_settings(self.s)

    def add_log(self, lvl, text):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        end = self.buf.get_end_iter()
        self.buf.insert_with_tags_by_name(end, ts + "  ", "time")
        self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), text + "\n", lvl if lvl in (
            "out", "cmd", "info", "ok", "warn", "err", "step") else "info")
        if self.buf.get_line_count() > 6000:
            self.buf.delete(self.buf.get_start_iter(), self.buf.get_iter_at_line(1000))
        self.tv.scroll_to_mark(self.buf.get_insert(), 0, False, 0, 0)
        self.tv.scroll_mark_onscreen(self.buf.get_insert())
        self.buf.place_cursor(self.buf.get_end_iter())
        line = "%s  [%s] %s" % (ts, lvl, text)
        if self.logfile:
            try:
                self.logfile.write(line + "\n")
                self.logfile.flush()
            except OSError:
                pass
        if lvl in ("ok", "warn", "err", "info", "step") and self.running:
            self.run_sub.set_text(text)

    def copy_log(self):
        txt = self.buf.get_text(self.buf.get_start_iter(), self.buf.get_end_iter(), False)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(txt, -1)

    def open_logs(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.spawn(["xdg-open", LOG_DIR])

    def open_snapshots(self):
        if which("timeshift-launcher"):
            self.spawn(["timeshift-launcher"])
        elif which("timeshift-gtk"):
            self.spawn(["pkexec", which("timeshift-gtk")])
        elif which("snapper-gui"):
            self.spawn(["snapper-gui"])
        else:
            self.dialog("Timeshift is not installed",
                        "Timeshift saves system snapshots so you can roll back an update or a tweak. OPC creates a "
                        "snapshot before Recommended runs once it is installed.",
                        "Install Timeshift",
                        lambda: self.start_run([TASKS["timeshift-install"]], "Install Timeshift"))

    def spawn(self, args):
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return True
        except OSError as e:
            self.msg("Could not start %s: %s" % (args[0], e), "adv") if hasattr(self, "client_msg") else None
            return False

    def dialog(self, title, body, primary, on_primary, secondary="Cancel"):
        d = Gtk.Dialog(transient_for=self.win, modal=True)
        styled(d, "opc")
        d.set_decorated(False)
        d.set_default_size(460, -1)
        area = d.get_content_area()
        inner = margins(vbox(12), 24, 24, 24, 24)
        inner.pack_start(label(title, "h2"), False, False, 0)
        inner.pack_start(label(body, "sub", wrap=True), False, False, 0)
        acts = hbox(8)
        acts.set_halign(Gtk.Align.END)
        b2 = button(secondary, "secondary")
        b1 = button(primary, "primary")
        b2.connect("clicked", lambda b: d.destroy())
        b1.connect("clicked", lambda b: (d.destroy(), on_primary()))
        acts.pack_start(b2, False, False, 0)
        acts.pack_start(b1, False, False, 0)
        inner.pack_start(margins(acts, 12), False, False, 0)
        ev = Gtk.EventBox()
        styled(ev, "card")
        ev.add(inner)
        area.pack_start(ev, True, True, 0)
        d.show_all()

    # ---------------------------------------------------------------- run engine
    def run_preset(self, key):
        ids = PRESETS[key]
        self.apply_preset(key)
        tasks = [t for t in CATALOG if t["id"] in ids]
        names = {"quick": "Quick clean", "recommended": "Recommended", "full": "Full tune-up"}
        self.confirm_and_run(tasks, names.get(key, key))

    def run_selected(self):
        tasks = [t for t in CATALOG if t["id"] in self.selected]
        self.confirm_and_run(tasks, "Optimizer run")

    def confirm_and_run(self, tasks, title):
        if not tasks or self.running:
            return
        adv = [t["name"] for t in tasks if t["risk"] == "Advanced"]
        if adv:
            self.dialog("Run %d advanced step%s?" % (len(adv), "" if len(adv) == 1 else "s"),
                        "These change how the system behaves and are hard to undo:\n\n" +
                        "\n".join("  " + a for a in adv) + "\n\nRead each description before you go on.",
                        "Run anyway", lambda: self.start_run(tasks, title))
        else:
            self.start_run(tasks, title)

    def start_run(self, tasks, title, after=None):
        if self.running:
            return
        self.running = True
        self.after = after
        self.stop_event.clear()
        self.run_title_text = title
        self.done_states = {}
        self.total = len(tasks)
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            self.logfile = open(os.path.join(LOG_DIR, "run-%s.log" % stamp), "w")
        except OSError:
            self.logfile = None
        for tid in self.rows:
            self.set_status(tid, "")
        for t in tasks:
            self.set_status(t["id"], "queued")
        self.run_title.set_text(title)
        self.run_sub.set_text("Starting")
        self.run_prog.set_fraction(0)
        set_dot(self.run_dot, C["mod"])
        self.btn_stop.show()
        self.btn_run.set_sensitive(False)
        self.toggle_console(True)
        self.add_log("step", "%s: %d step%s" % (title, len(tasks), "" if len(tasks) == 1 else "s"))
        self.t0 = time.time()
        threading.Thread(target=self.run_thread, args=(tasks,), daemon=True).start()

    def ui(self, fn, *a):
        GLib.idle_add(lambda: (fn(*a), False)[1])

    def on_event(self, ev):
        t = ev.get("t")
        if t == "log":
            self.add_log(ev.get("lvl", "info"), ev.get("msg", ""))
        elif t == "start":
            self.set_status(ev["id"], "running")
            self.add_log("step", TASKS[ev["id"]]["name"])
            self.run_sub.set_text(TASKS[ev["id"]]["name"])
        elif t == "done":
            self.done_states[ev["id"]] = ev["state"]
            self.set_status(ev["id"], ev["state"])
            if ev["state"] in ("ok", "skip", "fail"):
                self.add_log({"ok": "ok", "skip": "warn", "fail": "err"}[ev["state"]],
                             "%s: %s in %ss" % (TASKS[ev["id"]]["name"],
                                                {"ok": "done", "skip": "skipped", "fail": "failed"}[ev["state"]],
                                                ev.get("secs", 0)))
            self.run_prog.set_fraction(len(self.done_states) / float(max(self.total, 1)))

    def run_thread(self, tasks):
        emit = lambda ev: self.ui(self.on_event, ev)
        root_tasks = [t for t in tasks if t["root"]]
        user_tasks = [t for t in tasks if not t["root"]]
        if root_tasks:
            if self.is_root:
                execute(root_tasks, Ctx(emit, self.home, self.user, os.getuid(), LOG_DIR, self.stop_event))
            else:
                self.run_worker(root_tasks, emit)
        if user_tasks:
            execute(user_tasks, Ctx(emit, self.home, self.user, os.getuid(), LOG_DIR, self.stop_event))
        self.ui(self.finish_run)

    def run_worker(self, tasks, emit):
        pk = which("pkexec")
        if not pk:
            emit({"t": "log", "lvl": "err", "msg": "pkexec was not found (package: polkit or policykit-1). "
                                                   "Steps that need root were skipped."})
            for t in tasks:
                emit({"t": "done", "id": t["id"], "state": "skip", "secs": 0})
            return
        emit({"t": "log", "lvl": "info", "msg": "Asking for your password to run %d step%s as root" %
              (len(tasks), "" if len(tasks) == 1 else "s")})
        py = sys.executable or which("python3")
        cmd = [pk, py, SCRIPT, "--worker", "--ids", ",".join(t["id"] for t in tasks), "--home", self.home,
               "--user", self.user, "--uid", str(os.getuid()), "--logdir", LOG_DIR]
        try:
            self.worker = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, bufsize=1)
        except OSError as e:
            emit({"t": "log", "lvl": "err", "msg": "Could not start pkexec: %s" % e})
            return
        got_hello = False
        seen = set()
        for line in self.worker.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("t") == "hello":
                got_hello = True
                continue
            if ev.get("t") == "done":
                seen.add(ev["id"])
            if ev.get("t") != "end":
                emit(ev)
        self.worker.wait()
        err = (self.worker.stderr.read() or "").strip()
        rc = self.worker.returncode
        self.worker = None
        if not got_hello:
            why = "the password prompt was cancelled" if rc in (126, 127) else ("pkexec failed: %s" % (err or rc))
            emit({"t": "log", "lvl": "warn", "msg": "Root steps skipped, %s." % why})
        for t in tasks:
            if t["id"] not in seen:
                emit({"t": "done", "id": t["id"], "state": "stopped" if self.stop_event.is_set() else "skip",
                      "secs": 0})

    def stop_run(self):
        if not self.running:
            return
        self.stop_event.set()
        self.add_log("warn", "Stopping after the current command")
        w = self.worker
        if w and w.poll() is None:
            try:
                w.stdin.write("stop\n")
                w.stdin.flush()
            except (OSError, ValueError):
                pass

    def finish_run(self):
        st = list(self.done_states.values())
        ok, fail, skip = st.count("ok"), st.count("fail"), st.count("skip")
        stopped = self.stop_event.is_set()
        secs = int(time.time() - self.t0)
        dur = "%dm %ds" % (secs // 60, secs % 60) if secs >= 60 else "%ds" % secs
        result = "%d done, %d failed, %d skipped" % (ok, fail, skip)
        self.add_log("err" if fail else "ok", "%s finished in %s: %s%s" % (self.run_title_text, dur, result,
                                                                           ", stopped early" if stopped else ""))
        reboot = any(s == "ok" and "Reboot" in TASKS[i]["flags"] for i, s in self.done_states.items())
        if reboot or os.path.exists("/var/run/reboot-required"):
            self.add_log("warn", "Restart the computer to finish some changes")
        self.run_title.set_text("Stopped" if stopped else ("Finished with errors" if fail else "Finished"))
        self.run_sub.set_text("%s in %s%s" % (result, dur, ". Restart to finish." if reboot else ""))
        set_dot(self.run_dot, C["adv"] if fail else C["safe"])
        self.run_prog.set_fraction(1.0)
        self.btn_stop.hide()
        self.running = False
        self.refresh_sel()
        if self.logfile:
            self.logfile.close()
            self.logfile = None
        if self.after:
            self.after()
        elif self.total and any(TASKS[i]["group"] for i in self.done_states):
            self.s["last_run"] = {"title": self.run_title_text, "result": result,
                                  "when": datetime.datetime.now().strftime("%d %b %Y at %H:%M")}
            save_settings(self.s)
        self.update_overview()

    def on_close(self, *a):
        if self.running:
            self.dialog("A run is still going", "Closing now stops it after the current command. Finished steps "
                        "stay done.", "Stop and close", self.quit_now, "Keep running")
            return True
        self.quit_now()
        return False

    def quit_now(self):
        self.stop_event.set()
        w = self.worker
        if w and w.poll() is None:
            try:
                w.stdin.close()
            except OSError:
                pass
        Gtk.main_quit()


def gui_main(page="overview"):
    global Gtk, Gdk, GLib, Pango, GdkPixbuf
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk as _Gtk, Gdk as _Gdk, GLib as _GLib, Pango as _Pango, GdkPixbuf as _Pix
    except (ImportError, ValueError) as e:
        sys.stderr.write("OPC V7 needs GTK 3 for Python (PyGObject): %s\n\n"
                         "  Ubuntu, Debian, Mint:  sudo apt install python3-gi gir1.2-gtk-3.0\n"
                         "  Fedora:                sudo dnf install python3-gobject gtk3\n"
                         "  Arch:                  sudo pacman -S python-gobject gtk3\n"
                         "  openSUSE:              sudo zypper install python3-gobject-Gdk typelib-1_0-Gtk-3_0\n" % e)
        return 1
    Gtk, Gdk, GLib, Pango, GdkPixbuf = _Gtk, _Gdk, _GLib, _Pango, _Pix
    GLib.set_prgname("opc-v7")
    GLib.set_application_name("OPC V7")
    App(page)
    Gtk.main()
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        if os.geteuid() != 0:
            sys.stderr.write("--worker must run as root\n")
            sys.exit(2)
        sys.exit(worker_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-v"):
        print("OPC V7 for Linux %s" % APP_VERSION)
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "--list":
        for t in CATALOG:
            print("%-14s %-16s %-9s %-5s %s" % (t["id"], t["group"], t["risk"], "root" if t["root"] else "user",
                                                 t["name"]))
        sys.exit(0)
    page = sys.argv[sys.argv.index("--page") + 1] if "--page" in sys.argv[1:-1] else "overview"
    sys.exit(gui_main(page))
