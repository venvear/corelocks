"""Wait for a place, then run the command synchronously in the caller's cwd, environment and stdio."""
import os
import resource
import signal
import subprocess
import sys
import time

from . import adapt, journal, pool, procs


def _common(cfg, st, kind, cores, argv, key):
    return dict(id=str(os.getpid()), kind=kind, cores=cores if kind == "heavy" else None,
                cwd=journal.short_cwd(), cmd=journal.cmd_text(argv, cfg), key=key)


class Cancel(Exception):
    def __init__(self, signum):
        self.signum = signum


def _raise_cancel(n, frame):
    raise Cancel(n)


def _nested(st, label):
    """The call is nested only if `label` names a live job entry whose wrapper is one of our ancestors. A stale
    variable, a pid reused by somebody else, or a daemon that outlived its job queues like any other call."""
    return bool(label and label.isdigit() and int(label) in procs.ancestors() and pool.owns(st, label))


def run(cfg, st, kind, cores, argv, timeout=None, mem_max=0):
    """Returns the exit code: the command's, 124 on time limit (a limit of 0 means none), 137 when --mem-max stopped
    it, 130/143 when cancelled while waiting, 127/126 when it cannot be started."""
    me = os.getpid()
    # the profile key comes from the whole masked command, before the 200-character cut of the logged text
    key = adapt.cmd_key(journal.cmd_text(argv, cfg, cut=False), adapt.env_names(cfg))
    ev = lambda name, **kw: journal.write(st.dir, cfg, name, **dict(_common(cfg, st, kind, cores, argv, key), **kw))
    st.ensure()
    parent = os.environ.get("CORELOCKS_JOB") or os.environ.get("SLOT_ID")
    if _nested(st, parent):  # the parent already holds the cores and memory
        ev("nested", parent=parent)
        _exec(argv)
    limit = timeout if timeout is not None else cfg["timeout_" + kind]
    if isinstance(limit, str):
        from .config import parse_duration
        limit = parse_duration(limit)
    since = time.time()
    text = journal.cmd_text(argv, cfg)  # what the entries show (status, board): masked like the journal
    old = {s: signal.signal(s, _raise_cancel) for s in (signal.SIGTERM, signal.SIGHUP)}
    wfd = rfd = None
    mode = cfg["adaptive"] if kind == "heavy" else "off"
    est, src = cores, "order"
    if mode != "off":
        try:
            est, src = adapt.estimate(cfg, st.dir, key, cores, argv)
        except Exception:  # a broken profile or journal must never stop a command
            pass
    meta = {}
    try:
        wfd = pool.enqueue(st, me, since, text, kind, cores)
        ev("queued")
        logged, why = set(), set()
        while True:
            meta.clear()
            rfd, info = pool.take(cfg, st, kind, cores, me, since, text, est, meta)
            if rfd is not None:
                break
            why.add(info)
            if info == "mem" and "mem" not in logged:
                logged.add("mem")
                ev("wait_mem", free_pct=procs.free_pct())
            if info == "load" and "load" not in logged:
                logged.add("load")
                ev("wait_load", busy=round(meta["busy"], 1), est=est)
            if "would" in meta and "would" not in logged:
                logged.add("would")
                ev("adapt_would", **meta["would"])
            time.sleep(cfg["poll"])
    except (KeyboardInterrupt, Cancel) as e:
        n = e.signum if isinstance(e, Cancel) else signal.SIGINT
        ev("cancel", signal=int(n))
        return 128 + int(n)
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        if wfd is not None:
            _unlink(os.path.join(st.wait, str(me)))
            os.close(wfd)
    started = time.time()
    wait_s = int(started - since)
    try:
        ad = dict(mode=mode, key=key, est=est, src=src, meta=meta, why=sorted(why))
        return _supervise(cfg, st, kind, cores, argv, limit, mem_max, rfd, info, text, started, wait_s, ev, ad)
    finally:
        _unlink(info)  # before close: a background child that kept the descriptor must not keep the cores
        os.close(rfd)


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _entry_text(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _exec(argv):
    try:
        os.execvp(argv[0], argv)
    except OSError as e:
        print("corelocks: %s: %s" % (argv[0], e.strerror), file=sys.stderr)
        sys.exit(127 if isinstance(e, FileNotFoundError) else 126)


def _supervise(cfg, st, kind, cores, argv, limit, mem_max, rfd, rpath, text, started, wait_s, ev, ad):
    env = dict(os.environ, CORELOCKS_JOB=str(os.getpid()), SLOT_ID=str(os.getpid()))
    if kind == "heavy":
        env["CORELOCKS_CORES"] = str(cores)
        if cfg["export_jobs"]:
            env.setdefault(cfg["export_jobs"], str(cores))
    sig = []
    old = {s: signal.signal(s, lambda n, f: sig.append(n)) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    cpu0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        if cfg["nice"]:
            os.nice(cfg["nice"])
        os.set_inheritable(rfd, True)  # the command inherits the lock: alive = lock held
        proc = subprocess.Popen(argv, env=env, close_fds=False)  # and keeps the caller's own descriptors (3>, jobserver)
    except OSError as e:
        print("corelocks: %s: %s" % (argv[0], e.strerror), file=sys.stderr)
        rc = 127 if isinstance(e, FileNotFoundError) else 126
        ev("end", rc=rc, run_s=0, wait_s=wait_s)
        return rc
    pool.set_command(rfd, _entry_text(rpath), proc.pid)
    mode = ad["mode"]
    extra = dict(est=ad["est"], est_src=ad["src"], used_at_start=ad["meta"].get("used"),
                 over=ad["meta"].get("over")) if mode != "off" else {}
    if ad["why"]:
        extra["why"] = ad["why"]
    ev("start", pid=proc.pid, wait_s=wait_s, **extra)
    acct = adapt.Account(cfg, ad["est"], ad["src"] == "pinned", time.time()) if mode != "off" else None
    deadline = started + limit if limit > 0 else float("inf")
    peak, rc, forced = 0, None, None
    step = 1.0 if mem_max else 2.0
    nxt = time.monotonic() + step
    while rc is None:
        try:
            rc = proc.wait(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            pass
        if sig:
            forced = 128 + sig[0]
        elif time.time() >= deadline:
            forced = 124
            ev("limit", limit_s=int(limit), mem_peak_mb=peak)
        elif time.monotonic() >= nxt:
            nxt = time.monotonic() + step
            cpu, rss = procs.usage(procs.tree(proc.pid))
            peak = max(peak, rss)
            if acct:
                _account(acct, rpath, mode, cpu / 100, ev)
            if mem_max and rss > mem_max:
                forced = 137
                ev("oom", mem_mb=rss, mem_max_mb=mem_max)
        if forced:
            procs.stop(proc.pid, cfg["kill_grace"], proc)
            proc.wait()
            rc = forced
    for s, h in old.items():
        signal.signal(s, h)
    if rc < 0:
        rc = 128 + -rc
    cpu1 = resource.getrusage(resource.RUSAGE_CHILDREN)
    run_s = time.time() - started
    used = round((cpu1.ru_utime + cpu1.ru_stime - cpu0.ru_utime - cpu0.ru_stime) / max(run_s, 1), 1)
    # `end` is written before the place is released, so the next `start` in the journal never precedes it
    extra = {}
    if acct:
        extra = dict(acc_max=acct.max, acc_avg=acct.avg(time.time()), use_avg=acct.use(), est=ad["est"], est_src=ad["src"])
    if acct:  # only accounted runs feed the profile; never less than the rusage average (ps misses short processes)
        try:
            adapt.record(cfg, st.dir, ad["key"], adapt._used(dict(extra, cpu_used=used)), run_s, rc)
        except Exception:
            pass
    ev("end", rc=rc, run_s=int(run_s), wait_s=wait_s, cpu_used=used, mem_peak_mb=peak or None, **extra)
    return rc


def _account(acct, rpath, mode, live, ev):
    before, now = acct.acc, time.time()
    acct.update(now, live)
    if acct.acc != before:
        try:
            pool.set_acc(rpath, acct.acc, mode)
        except OSError:
            pass
    if acct.evt is None and acct.acc != acct.est or acct.evt and abs(acct.acc - acct.evt[1]) >= 1 and now - acct.evt[0] >= 30:
        ev("acc", **{"from": acct.evt[1] if acct.evt else acct.est, "to": acct.acc, "live": round(live, 2)})
        acct.evt = (now, acct.acc)
