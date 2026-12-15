"""`corelocks doctor`: check the install and the environment. Creates nothing."""
import fcntl
import os
import shutil
import stat
import sys
import tempfile

from . import procs
from .config import Config, state_dir


def _mem():
    if sys.platform == "darwin":
        out = procs._out(["sysctl", "-n", "kern.memorystatus_level"]).strip()
        return ("ok", "free memory %s%%" % out) if out.isdigit() else ("warn", "kern.memorystatus_level unreadable; free memory is taken as 100%")
    try:
        with open("/proc/meminfo") as f:
            if "MemAvailable:" in f.read():
                return "ok", "/proc/meminfo has MemAvailable"
    except OSError:
        pass
    return "warn", "free memory cannot be read; it is taken as 100%"


def _flock(directory):
    d = directory if os.path.isdir(directory) and os.access(directory, os.W_OK) else tempfile.gettempdir()
    fd1, path = tempfile.mkstemp(prefix=".doctor-", dir=d)
    fd2 = None
    try:
        fcntl.flock(fd1, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd2 = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "ok", "flock works in %s" % d
        return "fail", "a second exclusive flock on %s succeeded; this file system does not lock" % d
    except OSError as e:
        return "fail", "flock failed in %s: %s" % (d, e)
    finally:
        for fd in (fd1, fd2):
            if fd is not None:
                os.close(fd)
        os.unlink(path)


def _old_bash_jobs(directory):
    n = 0
    now = os.path.join(directory, "now")
    try:
        names = os.listdir(now)
    except OSError:
        return 0
    for name in names:
        try:
            with open(os.path.join(now, name), encoding="utf-8", errors="replace") as f:
                f = f.read().rstrip("\n").split("\t") + [""] * 5
        except OSError:
            continue
        if f[4] != "L" and f[0].isdigit() and procs.alive(int(f[0])):
            n += 1
    return n


def checks():
    """[(level, name, detail)]; level is ok, warn or fail."""
    r = []
    add = lambda *a: r.append(a)  # noqa: E731
    v = sys.version_info
    add("ok" if v >= (3, 9) else "fail", "python", "%d.%d.%d" % v[:3] + ("" if v >= (3, 9) else " (3.9 or newer needed)"))
    cfg = None
    try:
        cfg = Config()
        add("ok", "config", "readable")
    except Exception as e:
        add("fail", "config", str(e))
    d = state_dir()
    if os.path.isdir(d):
        add("ok" if os.access(d, os.W_OK) else "fail", "state dir", d + ("" if os.access(d, os.W_OK) else " is not writable"))
        mode = stat.S_IMODE(os.stat(d).st_mode)
        add("ok" if not mode & 0o077 else "warn", "permissions",
            "%o" % mode if not mode & 0o077 else "%o; run: chmod 700 %s" % (mode, d))
    elif os.path.exists(d):
        add("fail", "state dir", "%s is not a directory" % d)
    else:
        parent = os.path.dirname(os.path.abspath(d))
        while not os.path.exists(parent) and parent != os.path.dirname(parent):
            parent = os.path.dirname(parent)
        ok = os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK)
        add("warn" if ok else "fail", "state dir",
            d + (" will be created on first run" if ok else " does not exist and cannot be created"))
    lv, dt = _flock(d)
    add(lv, "flock", dt)
    lv, dt = _mem()
    add(lv, "memory", dt)
    add("ok" if shutil.which("ps") else "fail", "ps",
        "found" if shutil.which("ps") else "ps not found (Debian/Ubuntu: apt install procps); without it jobs are not "
        "accounted and a time limit stops only the command itself, not its children")
    if cfg:
        n = procs.ncpu()
        add("ok" if cfg["pool"] <= n else "warn", "pool", "%d cores of %d cpus" % (cfg["pool"], n))
    add("ok" if shutil.which("corelocks") else "warn", "path",
        "corelocks found in PATH" if shutil.which("corelocks") else "corelocks is not in PATH (the Claude Code hook and compat scripts look it up there)")
    old = _old_bash_jobs(d)
    add("warn" if old else "ok", "old jobs", "%d old bash-era jobs still running" % old if old else "none")
    return r


def run():
    res = checks()
    for lv, name, detail in res:
        print("%-5s %s: %s" % (lv, name, detail))
    return 1 if any(c[0] == "fail" for c in res) else 0
