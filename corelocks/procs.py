"""Machine and process information for macOS and Linux (ps/pgrep output is forced to the C locale)."""
import os
import re
import subprocess
import sys

ENV_C = dict(os.environ, LC_ALL="C")


def _out(cmd):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                              env=ENV_C, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def free_pct():
    """Free memory in percent (0-100); 100 if it cannot be read."""
    f = os.environ.get("CORELOCKS_FREE_PCT_FILE")  # test hook: read the number from a file
    if f:
        try:
            return int(open(f).read().strip())
        except (OSError, ValueError):
            pass
    if sys.platform == "darwin":
        out = _out(["sysctl", "-n", "kern.memorystatus_level"]).strip()
        if out.isdigit():
            return int(out)
        m = re.search(r"free percentage: (\d+)", _out(["memory_pressure"]))
        return int(m.group(1)) if m else 100
    try:
        info = dict(re.findall(r"^(\w+):\s+(\d+)", open("/proc/meminfo").read(), re.M))
        return int(100 * int(info["MemAvailable"]) / int(info["MemTotal"]))
    except (OSError, KeyError, ValueError):
        return 100


def busy_cores():
    """Cores the whole machine is using right now: sum of %cpu of all processes / 100."""
    f = os.environ.get("CORELOCKS_BUSY_FILE")  # test hook: read the number from a file
    if f:
        try:
            return float(open(f).read().strip())
        except (OSError, ValueError):
            pass
    return sum(float(x) for x in _out(["ps", "-A", "-o", "%cpu="]).split() if re.fullmatch(r"[\d.]+", x)) / 100


def ncpu():
    """CPUs this process may use (containers and taskset restrict it below the machine's count)."""
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # macOS
        return os.cpu_count() or 2


def load_avg():
    return os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0


def _table():
    """{pid: (ppid, start)} from one ps call; `start` is ps's own lstart text (to tell a reused pid apart)."""
    rows = {}
    for ln in _out(["ps", "-A", "-o", "pid=,ppid=,lstart="]).splitlines():
        p = ln.split(None, 2)
        if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
            rows[int(p[0])] = (int(p[1]), p[2].strip())
    return rows


def _tree(table, root):
    kids = {}
    for pid, (ppid, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out, todo = [], [root]
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


def tree(root):
    """root and all its descendants (one ps snapshot). A nested `timeout` can move children to another process
    group, so groups are not used."""
    return _tree(_table(), root)


def ancestors(pid=None):
    """Pids of the parents of `pid` (default: this process), nearest first."""
    table, out, p = _table(), [], pid or os.getpid()
    while p in table and table[p][0] > 1 and table[p][0] not in out:
        p = table[p][0]
        out.append(p)
    return out


def start_time(pid):
    """Start time of `pid` as epoch seconds (second resolution); None if there is no such process."""
    import time
    txt = _out(["ps", "-o", "lstart=", "-p", str(pid)]).strip()
    try:
        return int(time.mktime(time.strptime(txt, "%a %b %d %H:%M:%S %Y"))) if txt else None
    except ValueError:
        return None


def usage(pids):
    """(cpu percent, rss MB) summed over pids."""
    if not pids:
        return 0.0, 0
    cpu = rss = 0.0
    for ln in _out(["ps", "-o", "%cpu=,rss=", "-p", ",".join(map(str, pids))]).splitlines():
        p = ln.split()
        if len(p) == 2:
            cpu += float(p[0])
            rss += float(p[1])
    return cpu, int(rss / 1024)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop(root, grace, proc=None):
    """Stop `root` and its descendants: TERM the tree, wait up to `grace` seconds, then KILL. Before the KILL the
    tree is taken again (children started in the meantime) and snapshot members are killed only if they still have
    the start time they had (a pid may have been reused). `proc` is our own Popen child (a zombie looks alive to
    kill(0) until it is reaped, so it is asked through poll())."""
    import signal
    import time

    def up(p):
        return proc.poll() is None if proc is not None and p == proc.pid else alive(p)

    table = _table()
    snap = {p: table[p][1] for p in _tree(table, root) if p in table}
    targets = list(snap) or [root]
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        if sig == signal.SIGKILL:
            now = _table()
            targets = sorted(set(_tree(now, root)) | {p for p, st in snap.items() if p in now and now[p][1] == st})
        for p in targets:
            try:
                os.kill(p, sig)
            except OSError:
                pass
        end = time.monotonic() + wait
        while time.monotonic() < end and any(up(p) for p in targets):
            time.sleep(0.1)


def orphans(pattern, min_age):
    """PIDs of orphaned processes older than min_age seconds whose command matches the regex. Orphaned = parent is
    init (pid 1) or a subreaper such as `systemd --user`."""
    rx = re.compile(pattern)
    rows = {}
    for ln in _out(["ps", "-A", "-o", "pid=,ppid=,etime=,command="]).splitlines():
        p = ln.split(None, 3)
        if len(p) == 4 and p[0].isdigit() and p[1].isdigit():
            rows[int(p[0])] = (int(p[1]), p[2], p[3])
    res = []
    for pid, (ppid, etime, cmd) in rows.items():
        parent = rows.get(ppid, (0, "", ""))[2].split(" ")[0]
        if pid == os.getpid() or not rx.search(cmd) or not (ppid == 1 or os.path.basename(parent) in ("systemd", "init")):
            continue
        t = [int(x) for x in re.split(r"[-:]", etime)]
        age = t[-1] + 60 * t[-2] + (3600 * t[-3] if len(t) > 2 else 0) + (86400 * t[0] if "-" in etime else 0)
        if age >= min_age:
            res.append(pid)
    return res
