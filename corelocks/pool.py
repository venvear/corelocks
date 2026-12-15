"""The queue: a core pool and light places, guarded by flock. See docs/DESIGN.md for the on-disk protocol."""
import errno
import fcntl
import os
import sys
import time

from . import procs

MARK = "L"  # field 5 of a record / field 5 of a wait file: "liveness is the lock", not the pid


class State:
    def __init__(self, path):
        self.dir = path
        self.now = os.path.join(path, "now")
        self.wait = os.path.join(path, "wait")
        self.poollock = os.path.join(path, ".pool.lock")
        self.last_start = os.path.join(path, ".last-start")

    def ensure(self):
        for d in (self.dir, self.now, self.wait):
            if not os.path.isdir(d):
                os.makedirs(d, mode=0o700, exist_ok=True)
            else:  # the state folder holds command lines: tighten a folder that was created with looser modes
                m = os.stat(d)
                if m.st_mode & 0o077:
                    if m.st_uid == os.geteuid():
                        os.chmod(d, 0o700)
                    else:
                        print("corelocks: warning: %s belongs to another user and is not private" % d, file=sys.stderr)


def flock_open(path, timeout=None, poll=0.05):
    """Open `path` and take an exclusive flock; returns the fd, or None after `timeout` seconds.
    The inode is re-checked after locking: macOS lockf(1) unlinks its lock file on exit, and a lock on an
    unlinked file excludes nobody."""
    end = None if timeout is None else time.monotonic() + timeout
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise
            if end is not None and time.monotonic() >= end:
                return None
            time.sleep(poll)
            continue
        try:
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                return fd
        except FileNotFoundError:
            pass
        os.close(fd)


def is_held(path):
    """True if somebody holds the lock on `path`; None if the file is gone."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError as e:
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return True
        raise
    finally:
        os.close(fd)


def _int(s, default):
    return int(s) if s.isdigit() else default


def _num(s):
    try:
        return float(s)
    except ValueError:
        return 0.0


def _rec_fields(name, wait, f):
    f = f + [""] * 9
    if wait:
        return _int(name, 0), dict(since=_num(f[0]), dir=f[1], cmd=f[2], cores=f[3], new=f[4] == MARK, cmdpid=None)
    # field 4 (jobs) of a new record is "-" until the command starts, then "<command pid>:<its start time>"
    cp, _, cs = f[3].partition(":")
    return _int(f[0], 0), dict(start=_int(f[1], 0), dir=f[2], jobs=f[3], cmd=f[5], cores=f[6], new=f[4] == MARK,
                               cmdpid=_int(cp, None) if cs.isdigit() else None, cmdstart=_int(cs, 0),
                               ordered=_int(f[7], _int(f[6], None)),  # field 8; old records: field 7
                               observed=_int(f[8], None))             # field 9: accounted value in observe mode


def _alive(rec, pid, held, wait):
    if held is None:
        return False
    if not rec["new"]:  # bash-era entry: only a pid to go by
        return bool(pid and procs.alive(pid))
    if not held:
        return False
    if wait or rec["cmdpid"] is None or procs.alive(pid):
        return True
    # the wrapper is gone (kill -9): the entry lives while the command it started lives. A daemon that merely kept
    # the inherited descriptor does not count, and a reused pid is told apart by its start time
    return procs.start_time(rec["cmdpid"]) == rec["cmdstart"]


def _records(directory, wait, reap=False):
    """Live entries of now/ or wait/ as dicts. Entry fields (tab separated, shared with the bash-era layout):
    now/<kind>-<id>: pid start dir jobs tp cmd cores     wait/<pid>: since dir cmd cores [mark]
    With reap=True (caller holds .pool.lock) entries of ours that nobody holds any more are deleted."""
    out = []
    for name in sorted(os.listdir(directory)):
        if name.startswith("."):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                f = fh.read().rstrip("\n").split("\t")
        except OSError:
            continue
        pid, rec = _rec_fields(name, wait, f)
        # lock-protected entries live while the lock is held; bash-era ones only have a pid to go by
        if not _alive(rec, pid, is_held(path), wait):
            if reap and rec["new"]:
                _unlink(path)
            continue
        rec.update(name=name, path=path, pid=pid, kind=name.split("-")[0])
        out.append(rec)
    return out


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def running(st, kind=None, reap=False):
    return [r for r in _records(st.now, False, reap) if kind in (None, r["kind"])]


def waiting(st, kind=None, reap=False):
    rs = _records(st.wait, True, reap)
    return [r for r in rs if kind is None or (r["cores"].isdigit() == (kind == "heavy"))]


def cores_used(st, reap=False):
    # a bash-era heavy record has no core count: it counted as 2
    return sum(_int(r["cores"], 2) for r in running(st, "heavy", reap))


def owns(st, label):
    """True if a live job entry belongs to pid `label` (new entries: the wrapper pid; bash-era: the id in the name)."""
    return any(label == str(r["pid"]) or r["name"].split("-")[1:2] == [label] for r in running(st))


def _write(fd, text, truncate=True):
    if truncate:
        os.ftruncate(fd, 0)
    os.pwrite(fd, text.encode(), 0)


def set_command(fd, text, pid):
    """Record the command's pid and start time in field 4 (the text only grows, so a reader never sees it empty)."""
    f = text.rstrip("\n").split("\t")
    f[3] = "%d:%d" % (pid, procs.start_time(pid) or 0)
    _write(fd, "\t".join(f) + "\n", truncate=False)


def set_acc(path, acc, mode):
    """Rewrite the accounted cores in our own record (field 7; field 9 in observe mode). Both fields are two digits, so
    the text keeps its length and one pwrite replaces it: a reader never sees an empty or half-empty file."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        f = fh.read().rstrip("\n").split("\t")
    f[8 if mode == "observe" else 6] = "%02d" % acc
    fd = os.open(path, os.O_WRONLY)
    try:
        _write(fd, "\t".join(f) + "\n", truncate=False)
    finally:
        os.close(fd)


def take(cfg, st, kind, want, me, since, cmd, est=None, meta=None):
    """Try once to get a place. Returns (record_fd, record_path) on success or (None, reason): busy, fair, load or mem.
    Everything is decided under .pool.lock, including the memory check, so two jobs cannot both see 31% free.
    `est` is the estimate of a heavy job (default: `want`); with adaptive = on it is what counts, and the pool may
    be exceeded by `overcommit`. `meta` (a dict) receives used/over on success and `would` in observe mode."""
    mode = cfg["adaptive"] if kind == "heavy" else "off"
    est = min(est or want, 99)
    meta = {} if meta is None else meta
    lk = flock_open(st.poollock, timeout=20)
    if lk is None:
        return None, "busy"
    try:
        now = time.time()
        used = 0
        if kind == "heavy":
            used = cores_used(st, reap=True)
            limit = cfg["pool"] + (cfg["overcommit"] if mode == "on" else 0)
            full = used + (est if mode == "on" else want) > limit
            min_free = cfg["heavy_min_free_pct"]
            if mode == "observe" and full:  # would the new logic have admitted it?
                acc = sum(r["observed"] if r["observed"] is not None else _int(r["cores"], 2)
                          for r in running(st, "heavy"))
                if acc + est <= cfg["pool"] + cfg["overcommit"]:
                    meta["would"] = dict(order=want, est=est, used=used, used_acc=acc)
        else:
            full = len(running(st, "light", reap=True)) >= cfg["light_slots"]
            min_free = cfg["light_min_free_pct"]
        if full:
            return None, "busy"
        for w in waiting(st, kind, reap=True):
            if w["pid"] != me and w["since"] < since and now - w["since"] >= cfg["fair_after"]:
                return None, "fair"
        if mode == "on" and cfg["load_gate"]:
            busy = procs.busy_cores()
            if busy + est > cfg["pool"] + cfg["overcommit"]:
                meta["busy"] = busy
                return None, "load"
        free = procs.free_pct()
        try:
            with open(st.last_start) as fh:
                last = float(fh.read().strip())
        except (OSError, ValueError):
            last = 0.0
        if free < min_free or (now - last < cfg["start_gap"] and free < min_free + 10):
            return None, "mem"
        # the name carries the time: a pid reused while an orphaned command still holds an old entry must not collide
        path = os.path.join(st.now, "%s-%d-%d" % (kind, me, int(now * 1000)))
        fd = flock_open(path, timeout=5)
        if fd is None:
            return None, "busy"
        # heavy: cores (field 7) = accounted, field 8 = ordered, field 9 = accounted (observe mode only)
        cores = {"off": str(want), "on": "%02d" % est, "observe": "%02d" % want}[mode] if kind == "heavy" else "-"
        extra = "" if mode == "off" else "\t%02d" % want + ("\t%02d" % est if mode == "observe" else "")
        _write(fd, "%d\t%d\t%s\t-\t%s\t%s\t%s%s\n" % (me, int(now), os.path.basename(os.path.dirname(os.getcwd()))
                                                          + "/" + os.path.basename(os.getcwd()), MARK, cmd, cores, extra))
        meta.update(used=used, over=kind == "heavy" and mode == "on" and used + est > cfg["pool"])
        with open(st.last_start, "w") as fh:
            fh.write("%.3f\n" % now)
        return fd, path
    finally:
        os.close(lk)


def enqueue(st, me, since, cmd, kind, cores):
    """Create wait/<pid>, locked by us while we wait. Returns its fd. Created under .pool.lock so that `clean` and
    `take`, which also hold it, never meet a half-made entry."""
    lk = flock_open(st.poollock, timeout=20)
    if lk is None:
        raise OSError("cannot get %s" % st.poollock)
    try:
        fd = flock_open(os.path.join(st.wait, str(me)), timeout=5)
        if fd is None:
            raise OSError("cannot lock our wait entry")
        _write(fd, "%.3f\t%s\t%s\t%s\t%s\n" % (since, os.getcwd(), cmd, cores if kind == "heavy" else "-", MARK))
        return fd
    finally:
        os.close(lk)


def clean(st):
    """Remove entries nobody holds any more (bash-era ones: whose pid is dead). Hidden files in now/ belong to live
    bash jobs (.heavy-N.mem, .limit, .times) and are left alone. Returns the removed paths."""
    lk = flock_open(st.poollock, timeout=20)
    removed = []
    try:
        for d in (st.now, st.wait):
            for name in sorted(os.listdir(d)):
                if name.startswith("."):
                    continue
                path = os.path.join(d, name)
                try:
                    fd = os.open(path, os.O_RDWR)
                except OSError:
                    continue
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # refused = somebody holds it = alive
                    except OSError:
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        f = fh.read().rstrip("\n").split("\t")
                    pid, rec = _rec_fields(name, d == st.wait, f)
                    if rec["new"] or not procs.alive(pid):
                        _unlink(path)
                        removed.append(path)
                finally:
                    os.close(fd)
    finally:
        if lk is not None:
            os.close(lk)
    return removed
