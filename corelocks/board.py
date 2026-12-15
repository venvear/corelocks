"""Read-only web dashboard: live queue, load history and events from the state folder. Stdlib only.

Routes: / (the page), /api/state (live, polled every 2 s), /api/history?hours=N (journal and events, 1..168 h),
/api/metrics (CPU, GPU, memory series), /api/runs and /api/runs.csv (the whole journal, filtered), /api/rollup (hourly and
daily summaries). Everything else is 404. The board changes nothing in the state folder except its own metrics/ folder
(see metrics.py; --metrics-dir or CORELOCKS_METRICS_DIR puts it elsewhere) and loads nothing from outside.
The layout (one self-contained page, polling, CSP) follows the agentlanes board (Apache-2.0); the code is our own.
"""
import datetime
import fnmatch
import functools
import gzip
import json
import math
import os
import re
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import adapt, metrics, pool, procs

MAX_HOURS = 168
CACHE_MAX = 256
MAX_SPAN = 3 * 365 * 86400   # the longest range one request may ask for
LOOPBACK = ("127.0.0.1", "localhost", "::1")
_PREFIX = re.compile(r"^(env\s+|[A-Za-z_][A-Za-z0-9_]*=\S*\s+|bash\s+|python3\s+|sh -c\s+)+")
_TS = re.compile(r'"ts":"([^"]+)"')
_cache = {}          # (what, state_dir) -> (valid until, value)
_jcache = {}         # state_dir -> (signature, journal rows)
_acache = {}         # state_dir -> (signature, rows of the whole journal)
_colors_lock = threading.Lock()
_colors = {}         # job name -> palette index: a color follows the job, not its place in the list
_page = None

# Text of old bash-era events ("detail"), read only by _legacy_detail. The Russian words are written as escapes:
# code, ran, waited, cores taken, memory peak (MB), free, limit.
_LEGACY = {
    "code": (r"\u043a\u043e\u0434 (\d+)", int),
    "ran": (r"\u0448\u043b\u0430 (\d+) \u0441", int),
    "waited": (r"\u0436\u0434\u0430\u043b\u0430 (\d+) \u0441", int),
    "taken": (r"\u044f\u0434\u0435\u0440 \u0432\u0437\u044f\u0442\u043e ([\d.]+)", float),
    "peak": (r"\u043f\u0438\u043a \u043f\u0430\u043c\u044f\u0442\u0438 (\d+) \u041c\u0411", int),
    "free": (r"\u0441\u0432\u043e\u0431\u043e\u0434\u043d\u043e (\d+)\s*%", int),
    "limit": (r"\u043b\u0438\u043c\u0438\u0442 (\d+)", int),
}


def norm_cmd(c):
    """Command without env, NAME=value, bash/python3/sh -c (like shortCmd on the page)."""
    return _PREFIX.sub("", c)


_ENV = ()   # adapt_env of the served config: the names an old event's text may contribute to its key


@functools.lru_cache(maxsize=8192)
def _text_key(c):
    return adapt.cmd_key(c, _ENV)


def cmd_key(c, key=None):
    """One command key for lanes, tables, rollups and filters: the key the queue recorded, else (old events) the one
    parsed from the logged text like the queue's profiles."""
    return key or _text_key(c)


def _cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    val = fn()
    for k in [k for k, v in list(_cache.items()) if v[0] <= now]:   # keys with request times in them must not pile up
        _cache.pop(k, None)
    while len(_cache) >= CACHE_MAX:
        _cache.pop(next(iter(_cache)), None)    # oldest first
    _cache[key] = (now + ttl, val)
    return val


def _ts(s):
    """'2026-12-11 23:31:26' (local time) -> seconds; None if the text is not a time."""
    try:
        return datetime.datetime.fromisoformat(s.strip()).timestamp()
    except ValueError:
        return None


def _jts(s):
    """Seconds from the "ts" field at the start of an events.jsonl line (works with a +02:00 offset on 3.9)."""
    m = _TS.search(s)
    return _ts(m.group(1)) if m else None


def _tsv_ts(s):
    return _ts(s[:19])


def _num(s, cast=float):
    try:
        return cast(s)
    except (TypeError, ValueError):
        return None


def _short_dir(p):
    return "/".join(p.rstrip("/").split("/")[-2:])


def _legacy_detail(text):
    """Old free text of an event ("code 0, ran 52 s, ...") -> the same object the jsonl events give."""
    out = {}
    for k, (rx, cast) in _LEGACY.items():
        m = re.search(rx, text or "")
        out[k] = cast(m.group(1)) if m else None
    return out


def _tail(path, cutoff, tsfn):
    """Lines of one file with time >= cutoff, oldest first, as (time, text); read in blocks from the end, so a big
    file is not read whole. Second value: True when the window ends inside this file (older files are not needed)."""
    try:
        f = open(path, "rb")
    except OSError:
        return [], False
    with f:
        pos, buf, older = f.seek(0, 2), b"", False
        while pos > 0:
            step = min(262144, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            nl = buf.find(b"\n")
            if pos > 0 and nl >= 0:
                t = tsfn(buf[nl + 1:nl + 65].decode("utf-8", "replace"))   # first whole line of the block
                if t is not None and t < cutoff:
                    buf = buf[nl + 1:]
                    older = True
                    break
    out = []
    for ln in buf.decode("utf-8", "replace").split("\n"):
        t = tsfn(ln[:64]) if ln else None
        if t is not None and t >= cutoff:
            out.append((t, ln))
        elif t is not None:
            older = True
    return out, older


def _lines(base, cutoff, tsfn):
    """Lines of `base`, `base.1`, `base.2`... within the window, oldest first. Older files are read only if needed."""
    names = [base]
    while os.path.exists("%s.%d" % (base, len(names))):
        names.append("%s.%d" % (base, len(names)))
    chunks = []
    for n in names:
        part, older = _tail(n, cutoff, tsfn)
        chunks.append(part)
        if older:
            break
    return [x for part in reversed(chunks) for x in part]


def _has_old(state_dir, name):
    return any(os.path.exists(os.path.join(state_dir, name + s)) for s in ("", ".1"))


def _jsonl(state_dir, cutoff):
    """Events of events.jsonl* as dicts with "t" added. Records imported from an old tsv file are skipped while that
    file still exists: it is read directly, and both together would count a run twice."""
    skip = {n for n in ("journal.tsv", "events.tsv") if _has_old(state_dir, n)}
    out = []
    for t, ln in _lines(os.path.join(state_dir, "events.jsonl"), cutoff, _jts):
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("imported") not in skip:
            e["t"] = t
            out.append(e)
    return out


def _signature(state_dir):
    sig = []
    try:
        names = sorted(os.listdir(state_dir))
    except OSError:
        return None
    for n in names:
        if re.match(r"(events\.jsonl(\.\d+)?|journal\.tsv(\.1)?)$", n):
            try:
                st = os.stat(os.path.join(state_dir, n))
                sig.append((n, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
    return (int(time.time() // 600), tuple(sig))


def _load_rows(state_dir, cutoff=None):
    """Run results since `cutoff` (default: the last MAX_HOURS): [end, id, waited, ran, code, jobs, dir, cmd, ordered, used, peak MB, recorded key]."""
    cutoff = time.time() - MAX_HOURS * 3600 if cutoff is None else cutoff
    rows = []
    for e in _jsonl(state_dir, cutoff):
        if e.get("ev") == "end":
            rows.append([e["t"], "%s-%s" % (e.get("kind"), e.get("id")), e.get("wait_s"), e.get("run_s"), e.get("rc"), "",
                         e.get("cwd", ""), e.get("cmd", ""), e.get("cores"), e.get("cpu_used"), e.get("mem_peak_mb"),
                         e.get("key")])
    for t, ln in _lines(os.path.join(state_dir, "journal.tsv"), cutoff, _tsv_ts):
        f = ln.split("\t")
        if len(f) < 8:
            continue
        f += [""] * (11 - len(f))   # old rows have 8 or 10 fields
        rows.append([t, f[1], _num(f[2], int), _num(f[3], int), _num(f[4], int), f[5], f[6], f[7],
                     _num(f[8], int), _num(f[9]), _num(f[10], int), None])
    rows.sort(key=lambda r: r[0])
    return rows


def journal(state_dir, hours):
    sig = _signature(state_dir)
    if not sig or not sig[1]:
        return []
    if _jcache.get(state_dir, (None,))[0] != sig:   # one entry per folder: old signatures do not pile up
        _jcache[state_dir] = (sig, _load_rows(state_dir))
    cut = time.time() - hours * 3600
    return [r for r in _jcache[state_dir][1] if r[0] >= cut]


def all_rows(state_dir):
    """Every run of the journal, rotated files included (re-read when the files change, at most every 10 s)."""
    def load():
        sig = _signature(state_dir)
        if _acache.get(state_dir, (None,))[0] != sig:
            _acache[state_dir] = (sig, _load_rows(state_dir, 0) if sig and sig[1] else [])
        return _acache[state_dir][1]
    return _cached(("rows", state_dir), 10, load)


_SORT = {"end": 0, "wait": 2, "ran": 3, "rc": 4, "dir": 6, "cmd": 7, "ordered": 8, "used": 9, "peak": 10}
RUN_COLS = ("t", "id", "kind", "cmd", "dir", "rc", "ran", "wait", "ordered", "used", "peak")


class BadQuery(Exception):
    pass


def _qnum(q, name):
    v = q.get(name)
    if v in (None, ""):
        return None
    n = _num(v)
    if n is None or not math.isfinite(n):
        raise BadQuery(name)
    return n


def filter_runs(state_dir, q):
    """Runs of the whole journal that match the query (from, to, q, cmd, dir, kind, rc, min_s, max_s), sorted by `sort`
    (a column name, '-' in front = descending; default newest first)."""
    t0, t1, lo, hi = _qnum(q, "from"), _qnum(q, "to"), _qnum(q, "min_s"), _qnum(q, "max_s")
    text, folder, cmd, kind, rc = q.get("q", "").lower(), q.get("dir", "").lower(), q.get("cmd", ""), q.get("kind", ""), q.get("rc", "")
    if kind not in ("", "heavy", "light") or rc not in ("", "ok", "fail", "limit"):
        raise BadQuery("kind/rc")
    out = []
    for r in all_rows(state_dir):
        if (t0 is not None and r[0] < t0) or (t1 is not None and r[0] >= t1):
            continue
        if kind and not r[1].startswith(kind):
            continue
        if rc and not {"ok": r[4] == 0, "limit": r[4] == 124, "fail": r[4] not in (0, 124)}[rc]:
            continue
        if (lo is not None and (r[3] or 0) < lo) or (hi is not None and (r[3] or 0) > hi):
            continue
        if folder and folder not in (r[6] or "").lower():
            continue
        if cmd and cmd_key(r[7], r[11]) != cmd:
            continue
        if text and text not in r[7].lower() and text not in (r[6] or "").lower():
            continue
        out.append(r)
    sort = q.get("sort") or "-end"
    col = _SORT.get(sort.lstrip("-"))
    if col is None:
        raise BadQuery("sort")
    have = [r for r in out if r[col] is not None]
    none = [r for r in out if r[col] is None]
    have.sort(key=lambda r: r[col], reverse=sort[0] == "-")
    return have + none


def _run_row(r):
    return [r[0], r[1], r[1].split("-")[0], r[7], r[6], r[4], r[3], r[2], r[8], r[9], r[10]]


def runs(state_dir, q):
    rows = filter_runs(state_dir, q)
    per = int(max(1, min(500, _qnum(q, "per") or 50)))
    pages = max(1, -(-len(rows) // per))
    page_ = int(max(1, min(pages, _qnum(q, "page") or 1)))
    window = [r for r in all_rows(state_dir) if (_qnum(q, "from") is None or r[0] >= _qnum(q, "from")) and (_qnum(q, "to") is None or r[0] < _qnum(q, "to"))]
    counts = {}
    for r in window:
        k = cmd_key(r[7], r[11])
        counts[k] = counts.get(k, 0) + 1
    return {"total": len(rows), "page": page_, "pages": pages, "per": per, "cols": RUN_COLS,
            "rows": [_run_row(r) for r in rows[(page_ - 1) * per:page_ * per]],
            "cmds": [k for k, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:60]],
            "first": min((r[0] for r in all_rows(state_dir)), default=None)}


def _csv_cell(v):
    if v is None:
        return ""
    s = str(v)
    if not isinstance(v, (int, float)) and s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        s = "'" + s   # a spreadsheet must not run a command line as a formula
    return '"' + s.replace('"', '""') + '"' if re.search(r'[",\n\r]', s) else s


def runs_csv(state_dir, q):
    lines = [",".join(RUN_COLS)]
    for r in filter_runs(state_dir, q):
        row = _run_row(r)
        row[0] = datetime.datetime.fromtimestamp(r[0]).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(",".join(_csv_cell(v) for v in row))
    return "\n".join(lines) + "\n"


def _store(srv):
    return metrics.Store(srv.metrics_dir or os.environ.get("CORELOCKS_METRICS_DIR") or os.path.join(srv.state_dir, "metrics"))


def _range(q, default_hours=24):
    now = time.time()
    t1 = _qnum(q, "to")
    t1 = now if t1 is None else min(t1, now + 3600)
    t0 = _qnum(q, "from")
    t0 = t1 - default_hours * 3600 if t0 is None else t0
    if t0 >= t1:
        raise BadQuery("range")
    return max(0, t0, t1 - MAX_SPAN), t1


def _detail(e):
    d = e.get("detail")
    if isinstance(d, str):
        return _legacy_detail(d)
    return {"code": e.get("rc"), "ran": e.get("run_s"), "waited": e.get("wait_s"), "taken": e.get("cpu_used"),
            "peak": e.get("mem_peak_mb", e.get("mem_mb")), "free": e.get("free_pct"), "limit": e.get("limit_s")}


def events(state_dir, hours, limit=200):   # limit=None: all
    cutoff = time.time() - hours * 3600
    out = [[e["t"], e.get("ev"), str(e.get("id")), e.get("kind"), e.get("cores"), e.get("cwd", ""), e.get("cmd", ""),
            _detail(e)] for e in _jsonl(state_dir, cutoff)]
    for t, ln in _lines(os.path.join(state_dir, "events.tsv"), cutoff, _tsv_ts):
        f = ln.split("\t")
        if len(f) >= 7:
            f += [""] * (8 - len(f))
            out.append([t, f[1], f[2], f[3], _num(f[4], int), f[5], f[6], _legacy_detail(f[7])])
    out.sort(key=lambda x: x[0])
    return out[-limit:] if limit else out


def history(cfg, state_dir, hours):
    rows, short = [], {}
    for r in journal(state_dir, hours):
        if r[1].startswith("light") and r[3] is not None and r[3] < 5 and (r[2] or 0) < 5:
            k = cmd_key(r[7], r[11])   # the page does not draw these; "By command" counts them
            short[k] = short.get(k, 0) + 1
        else:
            rows.append(r)
    return {"hours": hours, "now": time.time(), "journal": rows, "short_light": short,
            "keys": {c: cmd_key(c) for c in {r[7] for r in rows}},   # the page groups lanes and tables by these (by text; a row's own key is r[11])
            "events": events(state_dir, hours),
            "cores_since": min([r[0] - (r[3] or 0) for r in journal(state_dir, MAX_HOURS) if r[8] is not None],
                               default=None)}


def _ps():
    """All processes in one call: {pid: (ppid, %cpu, MB, args)}; the page poll and the collector share one call a second."""
    return _cached(("ps",), 1, _ps_now)


def _ps_now():
    procs_ = {}
    for ln in procs._out(["ps", "-A", "-o", "pid=,ppid=,pcpu=,rss=,args="]).splitlines():
        p = ln.split(None, 4)
        if len(p) >= 4 and p[0].isdigit():
            procs_[int(p[0])] = (int(p[1]), _num(p[2]) or 0.0, (_num(p[3]) or 0.0) / 1024, p[4] if len(p) > 4 else "")
    return procs_


def _tree_sum(table, kids, root):
    cpu = mem = 0.0
    stack, seen = [root], set()
    while stack:
        p = stack.pop()
        if p in seen or p not in table:
            continue
        seen.add(p)
        cpu += table[p][1]
        mem += table[p][2]
        stack.extend(kids.get(p, ()))
    return cpu, mem


def _free_pct():
    return _cached(("mem",), 10, lambda: procs.free_pct())


def _color(name, live):
    with _colors_lock:
        for p in [p for p in _colors if p not in live]:
            del _colors[p]
        if name not in _colors:
            used = set(_colors.values())
            _colors[name] = next((i for i in range(6) if i not in used), len(_colors) % 6)
        return _colors[name]


def _read_fields(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readline().rstrip("\n").split("\t")
    except OSError:
        return None


def _names(directory):
    try:
        return sorted(n for n in os.listdir(directory) if not n.startswith("."))
    except OSError:
        return []


def _safe(fn, st):
    try:
        return fn(st)   # no now/ or wait/ folder yet: nothing runs
    except OSError:
        return []


def _medians(state_dir):
    by = {}
    for r in journal(state_dir, MAX_HOURS):
        if r[4] == 0 and r[3] is not None:
            by.setdefault(norm_cmd(r[7]), []).append(r[3])
    return {c: sorted(v)[(len(v) + 1) // 2 - 1] for c, v in by.items() if len(v) >= 3}


def _live_keys(state_dir, since):
    """{id: recorded key} of the jobs queued or started since `since`: the now/ and wait/ entries cannot carry the key
    (old wrappers read their format), so a live row takes it from the journal. `since` is the oldest live entry."""
    def load():
        return {str(e.get("id")): e["key"] for e in _jsonl(state_dir, since) if e.get("key") and e.get("ev") in ("queued", "start")}
    return _cached(("lkeys", state_dir, int(since)), 2, load)


def _live_id(name):
    """The pid of an entry name: `<kind>-<pid>-<ms>` in now/, `<pid>` in wait/."""
    p = name.split("-")
    return p[1] if len(p) > 1 else p[0]


def _state(cfg, state_dir):
    now = time.time()
    st = pool.State(state_dir)   # never ensure(): the board writes nothing
    pool_n, ncpu = cfg["pool"], procs.ncpu()
    table = _ps()
    kids = {}
    for pid, (pp, *_r) in table.items():
        kids.setdefault(pp, []).append(pid)
    med = _medians(state_dir)
    live = {r["name"]: r for r in _safe(pool.running, st)}   # liveness comes from the queue core: the held lock
    running, used_cores, used_ordered = [], 0, 0
    for n in _names(st.now):
        f = _read_fields(os.path.join(st.now, n))
        if not f or len(f) < 6:
            continue
        pid, start, dirn, jobs, tp, cmd, cores, ord8, acc9 = (f + [""] * 9)[:9]
        rec, kind = live.get(n), n.split("-")[0]
        alive = rec is not None
        start = _num(start, int) or now
        el = int(now - start)
        c = _num(cores, int)
        if kind == "heavy" and c is None:
            c = 2   # a bash-era record without a count counts as 2
        ordered = _num(ord8, int) if ord8 else c   # field 8, else field 7 (old records)
        accounted = _num(acc9, int) if acc9 else c  # field 9 (observe mode), else field 7
        cpu = mem = 0.0
        if alive:
            root = rec["cmdpid"] or (int(tp) if tp.isdigit() else rec["pid"])
            cpu, mem = _tree_sum(table, kids, root)
        m = med.get(norm_cmd(cmd))
        hint = ""
        if alive and m and el > 2 * m + 1:
            hint = "stuck" if cpu < 5 else ("loop" if cpu >= 100 else "slow")
        if alive and kind == "heavy":
            used_cores += accounted
            used_ordered += ordered
        running.append({"slot": n, "kind": kind, "pid": _num(pid, int), "start": start, "elapsed": el, "dir": dirn,
                        "jobs": jobs, "cmd": cmd, "ordered": ordered, "accounted": accounted, "cpu": round(cpu), "mem": round(mem),
                        "taken": round(cpu / 100, 2), "stale": not alive, "median": m, "hint": hint,
                        "color": _color(n, live) if alive else None})
    free_cores, free_pct = pool_n - used_cores, _free_pct()
    room = free_cores + (cfg["overcommit"] if cfg["adaptive"] == "on" else 0)  # what a new job may take
    live_wait = {r["name"]: r for r in _safe(pool.waiting, st)}
    waiting = []
    for n in _names(st.wait):
        f = _read_fields(os.path.join(st.wait, n))
        if not (f and len(f) >= 3 and n.isdigit()):
            continue
        since, dirn, cmd, cores = (f + [""] * 4)[:4]
        c, since = _num(cores, int), _num(since) or now
        if n not in live_wait:
            reason = "stale"
        elif free_pct < (cfg["heavy_min_free_pct"] if c is not None else cfg["light_min_free_pct"]):
            reason = "mem"
        elif c is None:
            reason = "places"   # a light job: all places are taken
        elif c > room:
            reason = "cores"
        elif any(o["cores"].isdigit() and o["since"] < since and now - o["since"] >= cfg["fair_after"]
                 for k, o in live_wait.items() if k != n):
            reason = "senior"
        else:
            reason = "turn"
        waiting.append({"pid": int(n), "since": since, "waited": int(now - since), "dir": _short_dir(dirn), "cmd": cmd,
                        "cores": c, "reason": reason, "free_cores": free_cores})
    waiting.sort(key=lambda w: w["since"])
    if running or waiting:   # the journal is read back only as far as the oldest live entry
        keys = _live_keys(state_dir, min([r["start"] for r in running] + [w["since"] for w in waiting]) - 5)
        for r in running:
            r["key"] = cmd_key(r["cmd"], keys.get(_live_id(r["slot"])))
        for w in waiting:
            w["key"] = cmd_key(w["cmd"], keys.get(_live_id(str(w["pid"]))))
    bg, pat = 0, cfg["extra_process_pattern"]
    if pat:
        try:
            rx = re.compile(pat, re.I)
            bg = sum(1 for p in table.values() if rx.search(p[3]))
        except re.error:
            pass
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    return {"now": now, "pool": pool_n, "used_cores": used_cores, "used_ordered": used_ordered, "ncpu": ncpu, "light_slots": cfg["light_slots"],
            "running": running, "waiting": waiting, "free_mem_pct": free_pct, "heavy_min_free": cfg["heavy_min_free_pct"],
            "light_min_free": cfg["light_min_free_pct"], "load": load,
            "cpu_busy": round(sum(p[1] for p in table.values()) / 100, 1), "bg_procs": bg,
            "bg_name": cfg["extra_process_label"] or pat,
            "taken_total": round(sum(r["taken"] for r in running if r["kind"] == "heavy" and not r["stale"]), 1),
            "reserve": max(0, ncpu - pool_n), "host": socket.gethostname().split(".")[0]}


def _snapshot(cfg, state_dir, sampler):
    """One machine snapshot plus the queue's side of it (cores ordered and, when the queue reports it, accounted)."""
    table = _ps()
    kids = {}
    for pid, (pp, *_r) in table.items():
        kids.setdefault(pp, []).append(pid)
    live = _safe(pool.running, pool.State(state_dir))
    rec = sampler.sample(table, kids, [r["cmdpid"] or r["pid"] for r in live if r["cmdpid"] or r["pid"]], free=_free_pct())
    heavy = [r for r in state(cfg, state_dir)["running"] if r["kind"] == "heavy" and not r["stale"]]
    rec["od"] = sum(r["ordered"] or 0 for r in heavy)
    acc = [r.get("accounted") for r in heavy]
    rec["ac"] = round(sum(acc), 2) if all(a is not None for a in acc) else None
    return rec


def collect_loop(cfg, state_dir, metrics_dir, stop):
    """Thread of the board process: a snapshot every metrics_interval seconds, the hourly summaries once an hour.
    Any failure skips one round: the page must not depend on this."""
    store, sampler, hour = metrics.Store(metrics_dir), metrics.Sampler(), None
    try:
        store.import_samples(state_dir)
    except (OSError, ValueError):
        pass
    while not stop.is_set():
        h = int(time.time() // 3600)
        if h != hour:
            hour = h    # set first: a failing round must not redo the whole backfill every few seconds
            try:
                store.maintain(all_rows(state_dir), cmd_key, keep_days=cfg["metrics_keep_days"])
            except Exception:
                pass
        try:
            store.append(_snapshot(cfg, state_dir, sampler))
        except Exception:
            pass
        stop.wait(max(1.0, cfg["metrics_interval"]))


def state(cfg, state_dir):
    return _cached(("state", state_dir), 1, lambda: _state(cfg, state_dir))   # several viewers: one ps a second


def page():
    global _page
    if _page is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.html"), encoding="utf-8") as f:
            _page = f.read()
    return _page


CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def host_ok(server, header):
    """Host header without the port, lower case: loopback, the --host value, or a match of an --allow-host glob."""
    h = (header or "").strip().lower()
    name = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.split(":")[0]
    if not name:
        return False
    if name in LOOPBACK or (server.host not in ("0.0.0.0", "::") and name == server.host.lower()):
        return True
    return any(fnmatch.fnmatchcase(name, g.lower()) for g in server.allow_hosts)


class Handler(BaseHTTPRequestHandler):
    server_version = "corelocks-board"
    timeout = 15

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype, attachment=None):
        b = body.encode("utf-8")
        gz = len(b) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "")
        if gz:
            b = gzip.compress(b, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        if attachment:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % attachment)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(b)

    def send_error(self, code, message=None, explain=None):   # same headers as every answer, not http.server's page
        self._send(code, "%s\n" % (message or HTTPStatus(code).phrase), "text/plain; charset=utf-8")

    def do_GET(self):
        s = self.server
        if not host_ok(s, self.headers.get("Host", "")):
            return self._send(403, "forbidden\n", "text/plain; charset=utf-8")
        u = urlsplit(self.path)
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, page(), "text/html; charset=utf-8")
            if u.path == "/api/state":
                return self._send(200, json.dumps(state(s.cfg, s.state_dir), ensure_ascii=False),
                                  "application/json; charset=utf-8")
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/api/metrics":
                t0, t1 = _range(q)
                return self._send(200, json.dumps(_cached(("series", s.state_dir, int(t0 // 10), int(t1 // 10)), 5,
                                                          lambda: _store(s).series(t0, t1)), separators=(",", ":")),
                                  "application/json; charset=utf-8")
            if u.path == "/api/rollup":
                t0, t1 = _range(q, 24 * 30)
                by = q.get("by", "hour")
                if by not in ("hour", "day"):
                    raise BadQuery("by")
                rows = _cached(("rollup", s.state_dir, int(t0 // 60), int(t1 // 60), by), 10,
                               lambda: _store(s).rollup(all_rows(s.state_dir), cmd_key, t0, t1, by))
                return self._send(200, json.dumps({"by": by, "from": t0, "to": t1, "rows": rows}, ensure_ascii=False,
                                                  separators=(",", ":")), "application/json; charset=utf-8")
            if u.path == "/api/runs":
                return self._send(200, json.dumps(runs(s.state_dir, q), ensure_ascii=False, separators=(",", ":")),
                                  "application/json; charset=utf-8")
            if u.path == "/api/runs.csv":
                return self._send(200, runs_csv(s.state_dir, q), "text/csv; charset=utf-8", "runs.csv")
            if u.path == "/api/history":
                h = _num(parse_qs(u.query).get("hours", ["24"])[0], int)
                h = 24 if h is None else max(1, min(MAX_HOURS, h))
                return self._send(200, json.dumps(history(s.cfg, s.state_dir, h), ensure_ascii=False,
                                                  separators=(",", ":")), "application/json; charset=utf-8")
        except BadQuery as e:
            return self._send(400, json.dumps({"error": "bad query", "field": str(e)}), "application/json")
        except Exception as e:   # one bad line must not take the page down
            return self._send(500, json.dumps({"error": type(e).__name__}), "application/json")
        return self._send(404, "not found\n", "text/plain; charset=utf-8")


class Server(ThreadingHTTPServer):
    pass


def make_server(cfg, state_dir, host="127.0.0.1", port=3004, allow_hosts=(), metrics_dir=None):
    cls = Server
    if ":" in host:   # an IPv6 address
        cls = type("Server6", (Server,), {"address_family": socket.AF_INET6})
    srv = cls((host, port), Handler)
    global _ENV
    _ENV = adapt.env_names(cfg) if cfg else ()
    _text_key.cache_clear()
    srv.cfg, srv.state_dir, srv.host, srv.allow_hosts, srv.metrics_dir = cfg, state_dir, host, list(allow_hosts), metrics_dir
    return srv


def serve(cfg, state_dir, host="127.0.0.1", port=3004, allow_hosts=(), metrics_dir=None):
    srv = make_server(cfg, state_dir, host, port, allow_hosts, metrics_dir)
    stop = threading.Event()
    if cfg["metrics_interval"] > 0 and os.path.isdir(state_dir):   # no state folder yet: nothing to measure, nothing is created
        threading.Thread(target=collect_loop, args=(cfg, state_dir, _store(srv).dir, stop), daemon=True).start()
    print("corelocks board: http://%s:%d/ (read-only, state %s)" % (host, srv.server_address[1], state_dir), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
    return 0
