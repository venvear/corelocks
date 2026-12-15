"""Machine metrics (CPU, GPU, memory, swap) and the long-term store of the dashboard. Stdlib only.

metrics/ (inside the state folder, or --metrics-dir) is written by the board process alone:
  raw-YYYY-MM-DD.jsonl  one snapshot every `metrics_interval` s, kept `metrics_keep_days` days
  hour.jsonl            one line per finished hour, kept forever: runs from the journal plus machine stats
  imported.json         marker of the one-off import of the temporary samples-*.jsonl files
Every metric that cannot be read is simply absent (None): the page hides its chart.
"""
import datetime
import glob
import json
import os
import re
import sys
import tempfile
import time

from . import procs

HOUR = 3600
FIELDS = ("cpu", "qcpu", "gpu", "qgpu", "gm", "mt", "mw", "mc", "ma", "mf", "qm", "sw", "swt", "fp", "od", "ac")
RAW_RANGE = 8 * 86400        # longer ranges are answered from the hourly summaries
RECENT = 36 * HOUR           # hours this recent are recomputed: a run that ended later still adds to them
_STAT = re.compile(r'"([^"]+)"=(\d+)')


# ---- parsers of the system tools (pure functions, tested on real output kept in tests/fixtures) ----
def parse_gpu(text):
    """`ioreg -r -d 1 -w 0 -c IOAccelerator` -> {gpu %, gpu_render %, gpu_mem MB} or None."""
    m = re.search(r'"PerformanceStatistics" = \{([^}]*)\}', text or "")
    if not m:
        return None
    s = {k: int(v) for k, v in _STAT.findall(m.group(1))}
    if "Device Utilization %" not in s:
        return None
    return {"gpu": s["Device Utilization %"], "gpu_render": s.get("Renderer Utilization %"),
            "gpu_mem": round(s.get("In use system memory", 0) / 1048576)}


def parse_gpu_clients(text):
    """`ioreg -r -c AGXDeviceUserClient -w 0 -l` -> {pid: accumulated GPU time in ns} (a pid may own several clients)."""
    out = {}
    for blk in (text or "").split("+-o ")[1:]:
        m = re.search(r'"IOUserClientCreator" = "pid (\d+),', blk)
        if m:
            out[int(m.group(1))] = out.get(int(m.group(1)), 0) + sum(int(x) for x in re.findall(r'"accumulatedGPUTime"=(\d+)', blk))
    return out


def parse_vm_stat(text):
    """`vm_stat` -> MB: mf free + speculative, ma active + inactive, mw wired, mc held by the compressor."""
    m = re.search(r"page size of (\d+) bytes", text or "")
    if not m:
        return None
    mb = int(m.group(1)) / 1048576
    p = {k: int(v) for k, v in re.findall(r"^Pages ([a-z ]+?):\s+(\d+)\.", text, re.M)}
    try:
        return {"mf": round((p["free"] + p["speculative"]) * mb), "ma": round((p["active"] + p["inactive"]) * mb),
                "mw": round(p["wired down"] * mb), "mc": round(p["occupied by compressor"] * mb)}
    except KeyError:
        return None


def parse_swap(text):
    """`sysctl -n vm.swapusage` -> (used MB, total MB) or None."""
    m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", text or "")
    return (round(float(m.group(2))), round(float(m.group(1)))) if m else None


def parse_meminfo(text):
    """/proc/meminfo -> the same keys as parse_vm_stat plus mt, sw, swt (MB); wired and compressed are not known."""
    i = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+)", text or "", re.M)}
    if "MemTotal" not in i:
        return None
    mt, mf = i["MemTotal"] // 1024, i.get("MemAvailable", i.get("MemFree", 0)) // 1024
    return {"mt": mt, "mf": mf, "ma": mt - mf, "sw": (i.get("SwapTotal", 0) - i.get("SwapFree", 0)) // 1024,
            "swt": i.get("SwapTotal", 0) // 1024}


def tree_pids(kids, roots):
    """The roots and all their descendants."""
    out, todo = set(), list(roots)
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo.extend(kids.get(p, ()))
    return out


class Sampler:
    """One snapshot per call. `table` is board._ps(), `kids` {ppid: [pid]}, `roots` the command pids of the running jobs.
    GPU time of the queue is the growth of accumulatedGPUTime of its processes since the previous call."""

    def __init__(self):
        self.prev = None   # (time, {pid: ns})

    def sample(self, table, kids, roots, now=None, free=None):
        now = now or time.time()
        rec = {"t": round(now, 1)}
        mine = tree_pids(kids, roots)
        rec["cpu"] = round(sum(p[1] for p in table.values()) / 100, 2)
        rec["qcpu"] = round(sum(table[p][1] for p in mine if p in table) / 100, 2)
        rec["qm"] = round(sum(table[p][2] for p in mine if p in table))
        if sys.platform == "darwin":
            g = parse_gpu(procs._out(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]))
            if g:
                rec["gpu"], rec["gm"] = g["gpu"], g["gpu_mem"]
                cur = parse_gpu_clients(procs._out(["ioreg", "-r", "-c", "AGXDeviceUserClient", "-w", "0", "-l"]))
                if self.prev and cur:
                    # the queue's part of the GPU time all clients used since the last call (a new pid counts whole)
                    grow = {p: max(0, cur[p] - self.prev[1].get(p, 0)) for p in cur}
                    tot = sum(grow.values())
                    rec["qgpu"] = round(g["gpu"] * sum(grow[p] for p in mine if p in grow) / tot, 1) if tot else 0.0
                self.prev = (now, cur) if cur else None
            vm = parse_vm_stat(procs._out(["vm_stat"]))
            mem = procs._out(["sysctl", "-n", "hw.memsize"]).strip()
            if vm:
                rec.update(vm)
                if mem.isdigit():
                    rec["mt"] = int(mem) // 1048576
            sw = parse_swap(procs._out(["sysctl", "-n", "vm.swapusage"]))
            if sw:
                rec["sw"], rec["swt"] = sw
        else:
            try:
                with open("/proc/meminfo") as f:
                    rec.update(parse_meminfo(f.read()) or {})
            except OSError:
                pass
        rec["fp"] = free if free is not None else procs.free_pct()
        return rec


# ---- statistics ----
def _p90(v):
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * 0.9 + 0.999999) - 1)]


def _mstats(recs):
    """{field: [avg, p90, max]} over the raw snapshots of one hour."""
    out = {}
    for f in FIELDS:
        v = [r[f] for r in recs if r.get(f) is not None]
        if v:
            out[f] = [round(sum(v) / len(v), 2), round(_p90(v), 2), round(max(v), 2)]
    return out


def run_hours(rows, key):
    """Journal rows [end, id, waited, ran, code, jobs, dir, cmd, ordered, used, peak, recorded key] -> {hour start: summary}.
    Counts, waits and peaks belong to the hour a run ended in; core-seconds are spread over the hours it covered.
    cmds[kind + " " + command] = [runs, run s, run s with cores, ordered core-s, used core-s, peak MB, wait s]."""
    acc = {}
    for r in rows:
        end, wait, ran, rc = r[0], r[2] or 0, r[3] or 0, r[4]
        heavy = r[1].startswith("heavy")
        k = ("h " if heavy else "l ") + key(r[7], *r[11:])
        he = int(end // HOUR * HOUR)
        a = acc.setdefault(he, {"waits": [], "runs": 0, "fail": 0, "lim": 0, "peak": 0, "ord": 0.0, "tak": 0.0, "cmds": {}})
        a["runs"] += 1
        a["fail"] += rc not in (0, 124)
        a["lim"] += rc == 124
        a["waits"].append(wait)
        a["peak"] = max(a["peak"], r[10] or 0)
        c = a["cmds"].setdefault(k, [0, 0, 0, 0.0, 0.0, 0, 0])
        c[0] += 1
        c[5] = max(c[5], r[10] or 0)
        c[6] += wait
        if ran <= 0:
            continue
        beg = end - ran
        h = int(beg // HOUR * HOUR)
        while h <= end:
            ov = min(end, h + HOUR) - max(beg, h)
            if ov > 0:
                b = acc.setdefault(h, {"waits": [], "runs": 0, "fail": 0, "lim": 0, "peak": 0, "ord": 0.0, "tak": 0.0, "cmds": {}})
                bc = b["cmds"].setdefault(k, [0, 0, 0, 0.0, 0.0, 0, 0])
                bc[1] += ov
                if heavy and r[8] is not None and r[9] is not None:
                    b["ord"] += r[8] * ov
                    b["tak"] += r[9] * ov
                    bc[2] += ov
                    bc[3] += r[8] * ov
                    bc[4] += r[9] * ov
            h += HOUR
    out = {}
    for h, a in acc.items():
        w = sorted(a["waits"])
        out[h] = {"h": h, "runs": a["runs"], "fail": a["fail"], "lim": a["lim"],
                  "wait_med": w[(len(w) + 1) // 2 - 1] if w else 0, "wait_p90": _p90(w) if w else 0,
                  "ord_ch": round(a["ord"] / HOUR, 3), "tak_ch": round(a["tak"] / HOUR, 3), "peak_mb": a["peak"],
                  "cmds": {k: [c[0], round(c[1]), round(c[2]), round(c[3], 1), round(c[4], 1), c[5], c[6]] for k, c in a["cmds"].items()}}
    return out


def merge_hours(recs, by):
    """Hour summaries -> one summary per bucket (`by` = "hour" or "day", local time) for charts and the by-command table."""
    out = {}
    for r in recs:
        d = datetime.datetime.fromtimestamp(r["h"])
        b = r["h"] if by == "hour" else int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        a = out.setdefault(b, {"h": b, "runs": 0, "fail": 0, "lim": 0, "wait_med": 0, "wait_p90": 0, "ord_ch": 0.0,
                               "tak_ch": 0.0, "peak_mb": 0, "cmds": {}, "m": {}, "_wm": 0, "_m": {}})
        a["runs"] += r["runs"]
        a["fail"] += r["fail"]
        a["lim"] += r["lim"]
        a["_wm"] += r["wait_med"] * r["runs"]
        a["wait_p90"] = max(a["wait_p90"], r["wait_p90"])
        a["ord_ch"] += r["ord_ch"]
        a["tak_ch"] += r["tak_ch"]
        a["peak_mb"] = max(a["peak_mb"], r["peak_mb"])
        for k, c in r["cmds"].items():
            t = a["cmds"].setdefault(k, [0] * 7)
            for i in range(7):
                t[i] = max(t[i], c[i]) if i == 5 else t[i] + c[i]
        for f, s in (r.get("m") or {}).items():
            a["_m"].setdefault(f, []).append(s)
    for a in out.values():
        a["wait_med"] = round(a.pop("_wm") / a["runs"]) if a["runs"] else 0
        a["ord_ch"], a["tak_ch"] = round(a["ord_ch"], 3), round(a["tak_ch"], 3)
        for f, ss in a.pop("_m").items():
            a["m"][f] = [round(sum(s[0] for s in ss) / len(ss), 2), round(max(s[1] for s in ss), 2), round(max(s[2] for s in ss), 2)]
    return [out[k] for k in sorted(out)]


def _empty(h):
    return {"h": h, "runs": 0, "fail": 0, "lim": 0, "wait_med": 0, "wait_p90": 0, "ord_ch": 0, "tak_ch": 0, "peak_mb": 0, "cmds": {}}


# ---- the store ----
class Store:
    def __init__(self, directory):
        self.dir = directory

    def _p(self, name):
        return os.path.join(self.dir, name)

    def append(self, rec):
        os.makedirs(self.dir, exist_ok=True)
        day = datetime.datetime.fromtimestamp(rec["t"]).strftime("%Y-%m-%d")
        with open(self._p("raw-%s.jsonl" % day), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def prune(self, keep_days, now=None):
        cut = (datetime.datetime.fromtimestamp(now or time.time()) - datetime.timedelta(days=keep_days)).strftime("%Y-%m-%d")
        for p in glob.glob(self._p("raw-*.jsonl")):
            if os.path.basename(p)[4:14] < cut:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    def raw(self, t0, t1):
        """Snapshots with t0 <= t < t1, oldest first."""
        out = []
        d = datetime.datetime.fromtimestamp(t0).date()
        last = datetime.datetime.fromtimestamp(min(t1, time.time() + 86400)).date()
        while d <= last:
            try:
                f = open(self._p("raw-%s.jsonl" % d.isoformat()), encoding="utf-8", errors="replace")
            except OSError:
                f = None
            if f:
                with f:
                    for ln in f:
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        if isinstance(r, dict) and t0 <= r.get("t", 0) < t1:
                            out.append(r)
            d += datetime.timedelta(days=1)
        out.sort(key=lambda r: r["t"])
        return out

    def hours(self):
        out = []
        try:
            with open(self._p("hour.jsonl"), encoding="utf-8") as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and "h" in r:
                        out.append(r)
        except OSError:
            pass
        return out

    def _write_hours(self, recs):
        os.makedirs(self.dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix="hour.", suffix=".tmp")   # a second board has its own temp file
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in recs))
            os.replace(tmp, self._p("hour.jsonl"))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _raw_first(self, default):
        days = [os.path.basename(p)[4:14] for p in glob.glob(self._p("raw-*.jsonl"))]
        try:
            return int(datetime.datetime.strptime(min(days), "%Y-%m-%d").timestamp()) // HOUR * HOUR if days else default
        except ValueError:
            return default

    def maintain(self, rows, key, now=None, keep_days=8):
        """Add the finished hours to hour.jsonl (the first call: the whole journal, backwards), refresh the recent ones
        and drop old raw files. Machine stats come from raw snapshots when there are any; an hour without them keeps what it had."""
        now = now or time.time()
        cur = int(now // HOUR * HOUR)
        old = {r["h"]: r for r in self.hours()}
        runs = run_hours(rows, key)
        jfirst = int(min((r[0] - (r[3] or 0) for r in rows), default=cur) // HOUR * HOUR)
        full = jfirst + HOUR   # the first hour of the journal may be cut: its numbers are kept only when nothing better exists
        first = min(jfirst, self._raw_first(cur))
        raw = {}
        for r in self.raw(first, cur):
            raw.setdefault(int(r["t"] // HOUR * HOUR), []).append(r)
        new = dict(old)
        for h in range(first, cur, HOUR):
            if h in old and (h < full or h < cur - RECENT) and h not in raw:
                continue
            rec = dict(runs.get(h) or _empty(h))
            if h in old and h < full:
                rec = dict(old[h])     # journal data of that hour is no longer complete: keep the stored summary
            if h in raw:
                rec["m"] = _mstats(raw[h])
            elif h in old and "m" in old[h]:
                rec["m"] = old[h]["m"]
            if rec["runs"] or rec["ord_ch"] or rec.get("m"):
                new[h] = rec
        if new != old:
            self._write_hours([new[h] for h in sorted(new)])
        self.prune(keep_days, now)

    def rollup(self, rows, key, t0, t1, by, now=None):
        """Hour summaries of [t0, t1] merged into `by` buckets. Stored hours carry the machine stats; hours the board has
        not stored yet (no collector, or the running hour) are computed from the journal on the spot."""
        now = now or time.time()
        cur = int(now // HOUR * HOUR)
        stored = {r["h"]: r for r in self.hours()}
        comp = run_hours(rows, key)
        full = int(min((r[0] - (r[3] or 0) for r in rows), default=cur) // HOUR * HOUR) + HOUR
        recs = dict(stored)
        for h, r in comp.items():
            if h in stored and h < full:
                continue    # the journal no longer has all of that hour
            recs[h] = dict(r, **({"m": stored[h]["m"]} if "m" in stored.get(h, {}) else {}))
        raw = self.raw(cur, now + 1)
        if raw:
            recs[cur] = dict(recs.get(cur) or _empty(cur), m=_mstats(raw))
        return merge_hours([r for h, r in sorted(recs.items()) if t0 - HOUR < h < t1], by)

    def series(self, t0, t1, now=None):
        """Columns for the charts: {"t0", "step", "n", "cols": {field: [value|None]}}. Up to 8 days from raw snapshots
        (about 1500 points up to a day, one-minute steps beyond), longer from the hourly averages."""
        span = t1 - t0
        if span <= RAW_RANGE:
            step = max(10, -(-int(span) // 1500)) if span <= 86400 else 60
            t0 = t0 // step * step
            n = int((t1 - t0) // step) + 1
            sums = {f: [0.0] * n for f in FIELDS}
            cnt = {f: [0] * n for f in FIELDS}
            for r in self.raw(t0, t1):
                i = int((r["t"] - t0) // step)
                if 0 <= i < n:
                    for f in FIELDS:
                        if r.get(f) is not None:
                            sums[f][i] += r[f]
                            cnt[f][i] += 1
            cols = {f: [round(sums[f][i] / cnt[f][i], 2) if cnt[f][i] else None for i in range(n)] for f in FIELDS if any(cnt[f])}
        else:
            step = HOUR
            t0 = t0 // HOUR * HOUR
            n = int((t1 - t0) // HOUR) + 1
            cols = {}
            for r in self.hours():
                i = int((r["h"] - t0) // HOUR)
                for f, s in (r.get("m") or {}).items():
                    if 0 <= i < n:
                        cols.setdefault(f, [None] * n)[i] = s[0]
        return {"t0": t0, "step": step, "n": n, "cols": cols}

    # ---- one-off import of the temporary samples-*.jsonl files (queue every 5 s, machine every 10 s) ----
    def import_samples(self, state_dir):
        os.makedirs(self.dir, exist_ok=True)
        try:   # the marker comes first: a second board starting now skips the import
            os.close(os.open(self._p("imported.json"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            return 0
        n = 0
        for path in sorted(glob.glob(os.path.join(state_dir, "samples-*.jsonl"))):
            with open(path, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    try:
                        r = _convert_sample(json.loads(ln))
                    except (ValueError, TypeError, KeyError):
                        continue
                    if r:
                        self.append(r)
                        n += 1
        with open(self._p("imported.json"), "w") as f:
            json.dump({"records": n, "at": time.time()}, f)
        return n


def _convert_sample(s):
    """A line of samples-machine-*.jsonl (gpu, memory in MB, bytes of GPU memory) or samples-*.jsonl (the queue)."""
    if not isinstance(s, dict) or "ts" not in s:
        return None
    if "gpu" in s:
        parts = [s.get(k, 0) for k in ("mem_free", "mem_active", "mem_inactive", "mem_spec", "mem_wired", "mem_compressed")]
        return {"t": s["ts"], "gpu": s["gpu"], "gm": round(s.get("gpu_mem", 0) / 1048576), "mt": round(sum(parts)),
                "mf": round(s.get("mem_free", 0) + s.get("mem_spec", 0)), "ma": round(s.get("mem_active", 0) + s.get("mem_inactive", 0)),
                "mw": round(s.get("mem_wired", 0)), "mc": round(s.get("mem_compressed", 0)), "sw": round(s.get("swap_used", 0))}
    run = s.get("run") or []
    return {"t": s["ts"], "cpu": s.get("cpu_busy"), "qcpu": round(sum(r.get("taken", 0) for r in run), 2),
            "qm": round(sum(r.get("mem", 0) for r in run)), "fp": s.get("free_mem"), "od": s.get("used_cores")}
