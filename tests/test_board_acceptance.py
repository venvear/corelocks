"""Acceptance tests of the dashboard (History, hourly rollups, machine metrics, runs API), written from the plan's
criteria and run over HTTP or the public Store API. Complements tests/test_metrics.py and class Routes of tests/test_board.py."""
import csv
import datetime
import http.client
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from base import BIN, ROOT  # noqa: E402
from test_board import BoardBase  # noqa: E402
from corelocks import board, metrics, procs  # noqa: E402

H = 3600
UTC = datetime.timezone.utc


def end_line(t, i, kind="heavy", cmd="bash tools/a.sh", cwd="w/a", rc=0, run_s=5, wait_s=0, cores=2, cpu_used=1.0, peak=100):
    """A line of events.jsonl: the end of a run at epoch second `t`."""
    d = dict(v=1, ts=datetime.datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds"), ev="end", id=str(i), kind=kind,
             cores=cores if kind == "heavy" else None, cwd=cwd, cmd=cmd, rc=rc, run_s=run_s, wait_s=wait_s,
             cpu_used=cpu_used if kind == "heavy" else None, mem_peak_mb=peak)
    return json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n"


def mrow(end, ran, wait=0, rc=0, kind="heavy", cmd="bash tools/a.sh", cores=2, used=1.0, peak=100, i=1):
    return [end, "%s-%d" % (kind, i), wait, ran, rc, "", "w/x", cmd, cores if kind == "heavy" else None, used, peak]


class Served(BoardBase):
    """A board server on a temporary port, with its own metrics folder."""

    def serve(self, metrics_dir=True, cfg=None):
        self.md = os.path.join(self.tmp, "m") if metrics_dir is True else metrics_dir
        self.srv = board.make_server(cfg or self.cfg(), self.dir, "127.0.0.1", 0, metrics_dir=self.md)
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))
        return self.srv

    def get(self, path, method="GET", headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=20)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        b = r.read()
        c.close()
        return r, b

    def api(self, path):
        r, b = self.get(path)
        self.assertEqual(r.status, 200, (path, b[:200]))
        return json.loads(b)

    def rotate(self):
        """What the queue does when events.jsonl is full: the files move up, the old ones are eventually dropped."""
        p = os.path.join(self.dir, "events.jsonl")
        for n in (".2", ".1", ""):
            if os.path.exists(p + n):
                os.unlink(p + n)
        board._cache.clear()
        board._jcache.clear()
        board._acache.clear()


def tree(path, skip=()):
    out = {}
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            p = os.path.join(root, n)
            if any(p == s or p.startswith(s + os.sep) for s in skip):
                continue
            st = os.stat(p)
            out[p] = (st.st_mtime_ns, st.st_size if os.path.isfile(p) else 0)
    return out


# ---------------------------------------------------------------- metrics store: rotation, rollups, robustness
class StoreAcceptance(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="corelocks-acc.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.st = metrics.Store(os.path.join(self.tmp, "metrics"))
        self.T0 = int(time.time() // H * H) - 40 * 86400

    def test_raw_files_rotate_after_keep_days_but_hours_stay(self):
        now = time.time()
        base = int((now - 20 * 86400) // H * H) + 1800            # the middle of an hour, so the snapshot and the run share it
        for days in (20, 9, 5, 0):
            self.st.append({"t": base + (20 - days) * 86400 if days else now, "cpu": 1.0})
        rows = [mrow(base + 60, 30)]
        self.st.maintain(rows, board.cmd_key, now, keep_days=8)
        left = sorted(n for n in os.listdir(self.st.dir) if n.startswith("raw-"))
        self.assertEqual(len(left), 2, left)       # 5 and 0 days old; 9 and 20 are gone
        old_hour = base // H * H
        got = {r["h"]: r for r in self.st.hours()}
        self.assertIn(old_hour, got)               # the hourly summary of the pruned day stays
        self.assertEqual(got[old_hour]["runs"], 1)
        self.assertEqual(got[old_hour]["m"]["cpu"][0], 1.0)   # and it has the machine stats taken from the raw file before it went

    def test_keep_days_is_a_parameter(self):
        now = time.time()
        for days in (1, 3, 6):
            self.st.append({"t": now - days * 86400, "cpu": 1.0})
        self.st.maintain([], board.cmd_key, now, keep_days=4)
        self.assertEqual(len([n for n in os.listdir(self.st.dir) if n.startswith("raw-")]), 2)

    def test_run_over_three_hours_spreads_core_seconds(self):
        # 4 cores ordered, 2 used; began 30 min into hour 0, ended 30 min into hour 2: 30 + 60 + 30 min
        end, ran = self.T0 + 2 * H + 1800, 2 * H
        self.st.maintain([mrow(end, ran, cores=4, used=2.0)], board.cmd_key, self.T0 + 10 * H)
        hs = {r["h"]: r for r in self.st.hours()}
        self.assertEqual(sorted(hs), [self.T0, self.T0 + H, self.T0 + 2 * H])
        self.assertEqual([hs[self.T0 + i * H]["ord_ch"] for i in range(3)], [2.0, 4.0, 2.0])
        self.assertEqual([hs[self.T0 + i * H]["tak_ch"] for i in range(3)], [1.0, 2.0, 1.0])
        self.assertEqual([hs[self.T0 + i * H]["runs"] for i in range(3)], [0, 0, 1])    # the count is for the hour it ended in
        self.assertAlmostEqual(sum(r["ord_ch"] for r in hs.values()), 4 * 2)            # nothing lost, nothing doubled
        self.assertEqual([hs[self.T0 + i * H]["cmds"]["h tools/a.sh"][1] for i in range(3)], [1800, 3600, 1800])

    def test_run_ending_exactly_on_the_hour_does_not_leak_into_the_next(self):
        self.st.maintain([mrow(self.T0 + H, 1800, cores=2, used=1.0)], board.cmd_key, self.T0 + 10 * H)
        hs = {r["h"]: r for r in self.st.hours()}
        self.assertAlmostEqual(sum(r["ord_ch"] for r in hs.values()), 1.0)    # 2 cores x 30 min

    def test_backfill_twice_is_idempotent(self):
        rows = [mrow(self.T0 + 600, 300, i=1), mrow(self.T0 + 2 * H + 20, 5400, rc=1, i=2), mrow(self.T0 + 5 * H, 60, rc=124, i=3)]
        now = self.T0 + 20 * H
        self.st.append({"t": self.T0 + 30, "gpu": 50.0})
        self.st.maintain(rows, board.cmd_key, now)
        with open(os.path.join(self.st.dir, "hour.jsonl"), "rb") as f:
            first = f.read()
        for _ in range(3):
            self.st.maintain(rows, board.cmd_key, now)
        with open(os.path.join(self.st.dir, "hour.jsonl"), "rb") as f:
            self.assertEqual(f.read(), first)
        hs = [r["h"] for r in self.st.hours()]
        self.assertEqual(len(hs), len(set(hs)))
        self.assertEqual(hs, sorted(hs))
        # a later start (an hour on) adds nothing twice either
        self.st.maintain(rows, board.cmd_key, now + 5 * H)
        hs2 = [r["h"] for r in self.st.hours()]
        self.assertEqual(hs2, hs)

    def test_corrupt_lines_are_skipped(self):
        os.makedirs(self.st.dir)
        day = datetime.datetime.fromtimestamp(self.T0).strftime("%Y-%m-%d")
        with open(os.path.join(self.st.dir, "raw-%s.jsonl" % day), "w") as f:
            f.write('{"t": %d, "cpu": 2.0}\n{"t": %d, "cp\n\n[1,2]\nnull\n\x00\x00garbage\n{"t": %d, "cpu": 4.0}\n' % (self.T0 + 5, self.T0 + 6, self.T0 + 10))
        good = {"h": self.T0, "runs": 2, "fail": 0, "lim": 0, "wait_med": 0, "wait_p90": 0, "ord_ch": 1, "tak_ch": 1, "peak_mb": 1, "cmds": {}}
        with open(os.path.join(self.st.dir, "hour.jsonl"), "w") as f:
            f.write(json.dumps(good) + '\n{"h": 17, "ru\n\n[3]\n"text"\n{"no_h": 1}\n' + json.dumps(dict(good, h=self.T0 + H)) + "\n")
        self.assertEqual([r["cpu"] for r in self.st.raw(self.T0, self.T0 + 60)], [2.0, 4.0])
        self.assertEqual([r["h"] for r in self.st.hours()], [self.T0, self.T0 + H])
        self.st.maintain([mrow(self.T0 + 100, 10)], board.cmd_key, self.T0 + 5 * H)     # a maintenance round survives both files
        self.assertEqual([r["h"] for r in self.st.hours()][:2], [self.T0, self.T0 + H])
        self.assertEqual(self.st.series(self.T0, self.T0 + 60)["cols"]["cpu"].count(None), len(self.st.series(self.T0, self.T0 + 60)["cols"]["cpu"]) - 2)

    def test_concurrent_maintenance_keeps_hour_jsonl_valid(self):
        n_hours = 600
        rows = [mrow(self.T0 + i * H + 60, 30, i=i) for i in range(n_hours)]
        code = ("import sys, time, json; sys.path.insert(0, %r)\nfrom corelocks import metrics, board\n"
                "rows = json.loads(sys.argv[2]); st = metrics.Store(sys.argv[1])\n"
                "while not __import__('os').path.exists(sys.argv[3]): time.sleep(0.001)\n"
                "for _ in range(25): st.maintain(rows, board.cmd_key, %r)\n") % (ROOT, self.T0 + (n_hours + 5) * H)
        go = os.path.join(self.tmp, "go")
        ps = [subprocess.Popen([sys.executable, "-c", code, self.st.dir, json.dumps(rows), go], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, universal_newlines=True) for _ in range(5)]
        try:
            open(go, "w").close()
            errs = []
            for p in ps:
                _, e = p.communicate(timeout=300)
                errs.append(e[-300:] if p.returncode else "")
        finally:
            for p in ps:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        with open(os.path.join(self.st.dir, "hour.jsonl"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        recs = [json.loads(ln) for ln in lines]          # every line whole
        hs = [r["h"] for r in recs]
        self.assertEqual(len(hs), n_hours)
        self.assertEqual(len(set(hs)), n_hours)           # no duplicate hours
        self.assertEqual([n for n in os.listdir(self.st.dir) if n != "hour.jsonl"], [])   # no leftovers

    # BUG: hour.jsonl is written through the fixed name hour.jsonl.tmp: a second board starting at the same moment replaces it
    # first and the slower one dies with FileNotFoundError in os.replace (the collector thread swallows it, but the round is lost)
    def test_two_writers_at_the_same_moment_both_finish(self):
        rows = [mrow(self.T0 + 600, 30)]
        real, nested = os.replace, []

        def replace(a, b):
            if not nested:
                nested.append(1)
                self.st.maintain(rows, board.cmd_key, self.T0 + 5 * H)    # the other board finishes its write in between
            return real(a, b)
        with mock.patch.object(metrics.os, "replace", replace):
            self.st.maintain(rows, board.cmd_key, self.T0 + 5 * H)
        self.assertEqual([r["h"] for r in self.st.hours()], [self.T0])


# ---------------------------------------------------------------- HTTP: rotation survival, steps, no-GPU
class Rollover(Served):
    def test_hourly_data_survives_journal_rotation(self):
        now = time.time()
        old = int((now - 20 * 86400) // H * H)
        self.w("events.jsonl.1", "".join(end_line(old + 300 + 60 * i, i, run_s=100) for i in range(3)))
        self.w("events.jsonl", end_line(now - 600, 99, run_s=20))
        self.serve()
        # a raw snapshot of the old day carries machine stats into its hour
        metrics.Store(self.md).append({"t": old + 100, "gpu": 70.0, "cpu": 3.0})
        store = metrics.Store(self.md)
        store.maintain(board.all_rows(self.dir), board.cmd_key, now, keep_days=8)
        w = "from=%d&to=%d" % (old, old + H)
        before = self.api("/api/rollup?by=hour&" + w)
        self.assertEqual(sum(r["runs"] for r in before["rows"]), 3)
        self.rotate()                                   # the old journal file is gone
        self.w("events.jsonl", end_line(now - 600, 99, run_s=20))
        after = self.api("/api/rollup?by=hour&" + w)
        self.assertEqual(after["rows"], before["rows"])
        self.assertEqual(self.api("/api/runs?from=%d&to=%d" % (old, old + H))["total"], 0)    # the runs themselves are gone
        m = self.api("/api/metrics?from=%d&to=%d" % (now - 30 * 86400, now))                   # per-hour averages, long range
        self.assertEqual(m["step"], H)
        i = int((old - m["t0"]) // H)
        self.assertEqual(m["cols"]["gpu"][i], 70.0)
        day = self.api("/api/rollup?by=day&from=%d&to=%d" % (old - 86400, now))
        self.assertEqual(sum(r["runs"] for r in day["rows"]), 4)       # old runs from the summary + the new one from the journal

    def test_backfill_reads_rotated_files(self):
        now = time.time()
        base = int((now - 5 * 86400) // H * H)
        self.w("events.jsonl.2", "".join(end_line(base + 100 + i, "a%d" % i) for i in range(4)))
        self.w("events.jsonl.1", "".join(end_line(base + 2 * H + 100 + i, "b%d" % i, rc=1) for i in range(3)))
        self.w("events.jsonl", "".join(end_line(base + 4 * H + 100 + i, "c%d" % i, rc=124) for i in range(2)))
        self.serve()
        metrics.Store(self.md).maintain(board.all_rows(self.dir), board.cmd_key, now)
        hs = {r["h"]: r for r in metrics.Store(self.md).hours()}
        self.assertEqual((hs[base]["runs"], hs[base + 2 * H]["runs"], hs[base + 4 * H]["runs"]), (4, 3, 2))
        self.assertEqual((hs[base + 2 * H]["fail"], hs[base + 4 * H]["lim"]), (3, 2))
        self.rotate()
        d = self.api("/api/rollup?by=hour&from=%d&to=%d" % (base, base + 5 * H))
        self.assertEqual(sum(r["runs"] for r in d["rows"]), 9)

    def test_metrics_step_selection(self):
        self.serve()
        store = metrics.Store(self.md)
        now = time.time()
        for i in range(9000):                    # a snapshot every 10 s for 25 hours
            store.append({"t": now - 90000 + 10 * i, "cpu": 1.0 + i % 3, "mt": 65536})
        short = self.api("/api/metrics?from=%d&to=%d" % (now - 600, now))
        self.assertEqual(short["step"], 10)
        self.assertLessEqual(short["n"], 62)
        self.assertEqual(len(short["cols"]["cpu"]), short["n"])
        day = self.api("/api/metrics?from=%d&to=%d" % (now - 86400, now))             # 24 h: thinned to about 1500 points
        self.assertLessEqual(day["n"], 1520)
        self.assertGreater(day["n"], 1000)
        self.assertGreaterEqual(day["step"], 10)
        self.assertEqual(len(day["cols"]["cpu"]), day["n"])
        self.assertGreater(len([v for v in day["cols"]["cpu"] if v is not None]), 1000)    # the thinning averages, it does not drop the data
        two = self.api("/api/metrics?from=%d&to=%d" % (now - 2 * 86400, now))        # beyond 24 h: per minute
        self.assertEqual(two["step"], 60)
        self.assertGreaterEqual(two["n"], 2 * 1440)
        eight = self.api("/api/metrics?from=%d&to=%d" % (now - 8 * 86400, now))
        self.assertEqual(eight["step"], 60)
        nine = self.api("/api/metrics?from=%d&to=%d" % (now - 9 * 86400, now))        # longer than 8 days: per hour
        self.assertEqual(nine["step"], H)
        self.assertLessEqual(nine["n"], 9 * 24 + 2)
        default = self.api("/api/metrics")
        self.assertEqual(default["step"] * default["n"] > 80000, True)                # the default window is 24 h

    def test_chart_values_are_averages_not_samples(self):
        self.serve()
        store = metrics.Store(self.md)
        now = time.time() // 60 * 60 - 3600
        for i, v in enumerate((10, 20, 30)):
            store.append({"t": now + 10 + i, "gpu": v})
        m = self.api("/api/metrics?from=%d&to=%d" % (now - 2 * 86400, now + 600))
        vals = [v for v in m["cols"]["gpu"] if v is not None]
        self.assertEqual(vals, [20.0])

    def test_no_gpu_means_absent_series_and_a_working_page(self):
        self.serve()
        cfg = self.cfg()
        cfg.v["metrics_interval"] = 0.05
        real = procs._out
        stop = threading.Event()
        with mock.patch.object(metrics.sys, "platform", "darwin"), \
                mock.patch.object(procs, "_out", lambda c: "" if c[0] == "ioreg" else real(c)):    # no ioreg on this machine
            t = threading.Thread(target=board.collect_loop, args=(cfg, self.dir, self.md, stop), daemon=True)
            t.start()
            try:
                self.wait_for(lambda: len(metrics.Store(self.md).raw(0, time.time() + 5)) >= 3)
            finally:
                stop.set()
                t.join(10)
        m = self.api("/api/metrics?from=%d&to=%d" % (time.time() - 600, time.time() + 5))
        self.assertIn("cpu", m["cols"])
        for k in ("gpu", "qgpu", "gm"):
            self.assertNotIn(k, m["cols"])
        for rec in metrics.Store(self.md).raw(0, time.time() + 5):
            self.assertTrue(rec.get("gpu") is None and rec.get("qgpu") is None)
        r, b = self.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn(b'id="gpusec" hidden', b)          # the chart is hidden until a series exists
        self.assertEqual(self.get("/api/rollup")[0].status, 200)
        self.assertEqual(self.get("/api/state")[0].status, 200)


# ---------------------------------------------------------------- /api/runs over the whole journal
CMDS = [("bash tools/verify_all.sh", "tools/verify_all.sh"), ("npm test", "npm test"), ("godot --headless -s x.gd", "godot x.gd --headless"),
        ("env A=1 pytest tests/", "pytest")]
DIRS = ["w/Alpha", "w/beta", "x/gamma-1", "работа/проект"]
COLS = ["t", "id", "kind", "cmd", "dir", "rc", "ran", "wait", "ordered", "used", "peak"]


class RunsApi(Served):
    N = 60

    def setUp(self):
        super().setUp()
        now = int(time.time())
        self.runs = []
        for i in range(self.N):
            kind = "light" if i % 3 == 0 else "heavy"
            cmd, key = CMDS[i % 4]
            self.runs.append(dict(t=now - (i * 37 + 2) * H - 17 * i, i=i, kind=kind, cmd=cmd, key=key, dir=DIRS[(i * 3) % 4],
                                  rc=[0, 0, 1, 124, 2][i % 5], ran=(i * 53) % 900 + 1, wait=(i * 11) % 120,
                                  ordered=None if kind == "light" else [2, 4, 8][i % 3],
                                  used=None if kind == "light" else (i % 7) * 0.5, peak=100 + i * 10))
        by_age = sorted(self.runs, key=lambda r: r["t"])        # oldest first
        parts = (by_age[:20], by_age[20:40], by_age[40:])
        for name, part in zip(("events.jsonl.2", "events.jsonl.1", "events.jsonl"), parts):
            self.w(name, "".join(end_line(r["t"], r["i"], r["kind"], r["cmd"], r["dir"], r["rc"], r["ran"], r["wait"],
                                          r["ordered"], r["used"], r["peak"]) for r in part))
        self.serve()

    def ids(self, qs):
        d = self.api("/api/runs?per=500" + ("&" + qs if qs else ""))
        return d, sorted(int(r[1].split("-")[1]) for r in d["rows"])

    def expect(self, pred):
        return sorted(r["i"] for r in self.runs if pred(r))

    def test_all_rows_incl_rotated_files(self):
        d, ids = self.ids("")
        self.assertEqual(d["total"], self.N)
        self.assertEqual(ids, list(range(self.N)))
        self.assertEqual(d["cols"], COLS)
        self.assertEqual(d["first"], min(r["t"] for r in self.runs))
        self.assertEqual(set(d["cmds"]), {k for _, k in CMDS})
        row = next(r for r in d["rows"] if r[1] == "heavy-1")
        src = self.runs[1]
        self.assertEqual((row[0], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9], row[10]),
                         (src["t"], "heavy", src["cmd"], src["dir"], src["rc"], src["ran"], src["wait"], src["ordered"], src["used"], src["peak"]))

    def test_every_filter(self):
        runs = self.runs
        tmid = sorted(r["t"] for r in runs)[30]
        lo, hi = runs[10]["ran"], runs[20]["ran"]
        lo, hi = min(lo, hi), max(lo, hi)
        cases = [
            ("kind=heavy", lambda r: r["kind"] == "heavy"),
            ("kind=light", lambda r: r["kind"] == "light"),
            ("rc=ok", lambda r: r["rc"] == 0),
            ("rc=limit", lambda r: r["rc"] == 124),
            ("rc=fail", lambda r: r["rc"] not in (0, 124)),
            ("q=ALPHA", lambda r: "alpha" in r["dir"].lower()),                      # folder, any case
            ("q=NPM", lambda r: "npm" in r["cmd"].lower()),                          # command, any case
            ("q=" + quote("ПРОЕКТ"), lambda r: "проект" in r["dir"]),
            ("q=nothing-like-this", lambda r: False),
            ("dir=beta", lambda r: "beta" in r["dir"].lower()),
            ("dir=" + quote("РАБОТА"), lambda r: "работа" in r["dir"]),
            ("cmd=" + quote("tools/verify_all.sh"), lambda r: r["key"] == "tools/verify_all.sh"),
            ("cmd=" + quote("npm test"), lambda r: r["key"] == "npm test"),
            ("cmd=" + quote("godot x.gd --headless"), lambda r: r["key"] == "godot x.gd --headless"),
            ("cmd=" + quote("pytest"), lambda r: r["key"] == "pytest"),
            ("cmd=nope", lambda r: False),
            ("min_s=%d" % lo, lambda r: r["ran"] >= lo),
            ("max_s=%d" % hi, lambda r: r["ran"] <= hi),
            ("min_s=%d&max_s=%d" % (lo, hi), lambda r: lo <= r["ran"] <= hi),
            ("from=%d" % tmid, lambda r: r["t"] >= tmid),
            ("to=%d" % tmid, lambda r: r["t"] < tmid),
            ("from=%d&to=%d" % (tmid - 20 * 86400, tmid), lambda r: tmid - 20 * 86400 <= r["t"] < tmid),
            ("kind=heavy&rc=fail&q=alpha&min_s=5", lambda r: r["kind"] == "heavy" and r["rc"] not in (0, 124) and "alpha" in r["dir"].lower() and r["ran"] >= 5),
            ("rc=ok&cmd=npm%20test&from=" + str(tmid), lambda r: r["rc"] == 0 and r["key"] == "npm test" and r["t"] >= tmid),
        ]
        for qs, pred in cases:
            d, ids = self.ids(qs)
            self.assertEqual(ids, self.expect(pred), qs)
            self.assertEqual(d["total"], len(ids), qs)
        self.assertGreater(self.ids("rc=fail&kind=heavy")[0]["total"], 0)       # the data does exercise the filters

    def test_filters_reach_rows_in_the_oldest_rotated_file(self):
        oldest = min(self.runs, key=lambda r: r["t"])
        d, ids = self.ids("to=%d" % (oldest["t"] + 1))
        self.assertEqual(ids, [oldest["i"]])

    def test_sort_both_ways(self):
        key = {"end": "t", "wait": "wait", "ran": "ran", "rc": "rc", "dir": "dir", "cmd": "cmd", "ordered": "ordered",
               "used": "used", "peak": "peak"}
        col = {"end": 0, "wait": 7, "ran": 6, "rc": 5, "dir": 4, "cmd": 3, "ordered": 8, "used": 9, "peak": 10}
        for name in key:
            for sign in ("", "-"):
                d = self.api("/api/runs?per=500&sort=%s%s" % (sign, name))
                vals = [r[col[name]] for r in d["rows"] if r[col[name]] is not None]
                self.assertEqual(vals, sorted(vals, reverse=bool(sign)), sign + name)
                self.assertEqual(d["total"], self.N)
        d = self.api("/api/runs?per=500")           # default: newest first
        self.assertEqual([r[0] for r in d["rows"]], sorted((r["t"] for r in self.runs), reverse=True))

    def test_pages_cover_everything_once(self):
        full = self.api("/api/runs?per=500&sort=ran")["rows"]
        got, page = [], 1
        while True:
            d = self.api("/api/runs?per=7&sort=ran&page=%d" % page)
            self.assertEqual((d["total"], d["per"], d["pages"]), (self.N, 7, -(-self.N // 7)))
            self.assertLessEqual(len(d["rows"]), 7)
            got += d["rows"]
            if page >= d["pages"]:
                break
            page += 1
        self.assertEqual(got, full)

    def test_per_and_page_bounds(self):
        for per in ("0", "-5", "1", "500", "501", "100000", "2.5", ""):
            d = self.api("/api/runs?per=" + per)
            self.assertTrue(1 <= d["per"] <= 500, per)
            self.assertLessEqual(len(d["rows"]), d["per"], per)
        self.assertEqual(self.api("/api/runs?per=1000")["per"], 500)
        for page in ("0", "-3", "9999", "1e30"):
            d = self.api("/api/runs?per=10&page=" + page)
            self.assertTrue(1 <= d["page"] <= d["pages"], page)
            self.assertTrue(d["rows"], page)             # a page past the end shows the last one, not an empty table
        d = self.api("/api/runs?q=zzzz-nothing")
        self.assertEqual((d["total"], d["page"], d["pages"], d["rows"]), (0, 1, 1, []))

    def test_bad_parameters_are_400_never_500(self):
        routes = ("/api/runs", "/api/runs.csv")
        bad = ["rc=boom", "kind=x", "sort=nope", "sort=-", "from=abc", "to=1,5", "min_s=x", "max_s=%20", "per=abc", "page=1x",
               "from=1&to=abc", "per=%00"]
        for route in routes:
            for q in bad:
                if route.endswith(".csv") and q.split("=")[0] in ("per", "page"):
                    continue      # the CSV is not paged: these two do not apply to it
                self.assertEqual(self.get("%s?%s" % (route, q))[0].status, 400, (route, q))
        for q in ("from=abc", "to=abc", "from=10&to=5", "by=week", "by=day;", "from=1e", "by=hour&to=x"):
            self.assertEqual(self.get("/api/rollup?" + q)[0].status, 400, q)
        for q in ("from=abc", "to=abc", "from=10&to=5", "from=%20"):
            self.assertEqual(self.get("/api/metrics?" + q)[0].status, 400, q)

    def test_non_finite_numbers_in_ranges_never_500(self):
        for route in ("/api/runs", "/api/runs.csv", "/api/rollup", "/api/metrics"):
            for q in ("from=nan", "from=inf", "to=inf", "from=-inf", "min_s=nan", "max_s=inf", "from=1e999"):
                if route != "/api/runs" and q.startswith(("min_s", "max_s")):
                    continue
                self.assertIn(self.get("%s?%s" % (route, q))[0].status, (200, 400), (route, q))

    # BUG: per=nan/inf and page=nan/inf make int() raise ValueError/OverflowError: /api/runs answers 500 instead of 400
    def test_non_finite_per_and_page_are_400(self):
        for q in ("per=nan", "per=inf", "per=1e999", "page=nan", "page=inf", "page=-inf"):
            self.assertEqual(self.get("/api/runs?" + q)[0].status, 400, q)

    # BUG: to=nan survives min(); the range maths then raises ValueError: /api/rollup and /api/metrics answer 500 instead of 400
    def test_non_finite_to_is_400_on_rollup_and_metrics(self):
        for route in ("/api/rollup", "/api/metrics"):
            self.assertEqual(self.get(route + "?to=nan")[0].status, 400, route)

    def test_only_get(self):
        before = tree(self.dir)
        for path in ("/api/runs", "/api/runs.csv", "/api/rollup", "/api/metrics", "/api/runs?q=x"):
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                r, _ = self.get(path, method, body=b"a=b" if method != "DELETE" else None)
                self.assertNotEqual(r.status, 200, (method, path))
                self.assertLess(r.status, 600)
        self.assertEqual(tree(self.dir), before)
        self.assertEqual(self.get("/api/runs")[0].status, 200)

    def test_csv_same_filters_header_and_row_count(self):
        for qs, pred in (("", lambda r: True), ("rc=fail", lambda r: r["rc"] not in (0, 124)), ("kind=light&q=alpha", lambda r: r["kind"] == "light" and "alpha" in r["dir"].lower()),
                         ("cmd=npm%20test&min_s=100", lambda r: r["key"] == "npm test" and r["ran"] >= 100)):
            r, b = self.get("/api/runs.csv" + ("?" + qs if qs else ""))
            self.assertEqual(r.status, 200)
            self.assertTrue(r.getheader("Content-Type").startswith("text/csv"))
            rows = list(csv.reader(io.StringIO(b.decode("utf-8"))))
            self.assertEqual(rows[0], COLS, qs)
            self.assertEqual(len(rows) - 1, len(self.expect(pred)), qs)
            self.assertEqual(sorted(int(x[1].split("-")[1]) for x in rows[1:]), self.expect(pred), qs)
            self.assertTrue(all(len(x) == len(COLS) for x in rows), qs)
        # the CSV is not paged: all the matching rows, however small `per`
        self.assertEqual(len(self.get("/api/runs.csv?per=3&page=2")[1].decode().splitlines()), self.N + 1)

    def test_csv_matches_runs_row_by_row(self):
        api = self.api("/api/runs?per=500&sort=end")["rows"]
        rows = list(csv.reader(io.StringIO(self.get("/api/runs.csv?sort=end")[1].decode("utf-8"))))[1:]
        self.assertEqual([x[1] for x in rows], [r[1] for r in api])
        for x, r in zip(rows, api):
            self.assertEqual(datetime.datetime.strptime(x[0], "%Y-%m-%d %H:%M:%S").timestamp(), r[0])
            self.assertEqual((x[3], x[4], x[5], x[6]), (r[3], r[4], str(r[5]), str(r[6])))


class CsvSafety(Served):
    def setUp(self):
        super().setUp()
        now = int(time.time())
        self.cmds = ["=1+1", "+SUM(A1)", "-2+3", "@SUM(A1)", "=cmd|' /C calc'!A0", "\tTAB", "plain, with \"quotes\" and, commas",
                     "echo ключ ☃ 日本語", "two\nlines"]
        self.dirs = ["=HYPERLINK(\"http://x\")", "+d", "-d", "@d", "d", "d", "работа/☃", "d", "d"]
        self.w("events.jsonl", "".join(end_line(now - 100 * i - 10, i, cmd=c, cwd=d) for i, (c, d) in enumerate(zip(self.cmds, self.dirs))))
        self.serve()

    def cells(self):
        r, b = self.get("/api/runs.csv?sort=end")
        self.assertEqual(r.status, 200)
        self.assertIn("utf-8", r.getheader("Content-Type").lower())
        text = b.decode("utf-8")               # must be valid UTF-8
        return list(csv.reader(io.StringIO(text, newline="")))[1:]

    def test_no_cell_starts_like_a_formula(self):
        rows = self.cells()
        self.assertEqual(len(rows), len(self.cmds))
        for row in rows:
            for c in row:
                self.assertNotIn(c[:1], ("=", "+", "-", "@", "\t", "\r"), row)

    def test_original_text_is_kept_behind_the_guard(self):
        by_id = {int(r[1].split("-")[1]): r for r in self.cells()}
        for i, (c, d) in enumerate(zip(self.cmds, self.dirs)):
            for got, want in ((by_id[i][3], c), (by_id[i][4], d)):
                self.assertTrue(got == want or got == "'" + want, (got, want))     # plain text untouched, a formula only gets a mark in front
                if want[:1] not in ("=", "+", "-", "@", "\t"):
                    self.assertEqual(got, want)

    def test_non_ascii_and_specials_intact(self):
        by_id = {int(r[1].split("-")[1]): r for r in self.cells()}
        self.assertEqual(by_id[7][3], self.cmds[7])
        self.assertEqual(by_id[6][4], self.dirs[6])
        self.assertEqual(by_id[6][3], self.cmds[6])
        self.assertEqual(by_id[8][3], self.cmds[8])


# ---------------------------------------------------------------- rollup against runs
class RollupConsistency(Served):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.base = int(self.now // H * H) - 6 * 86400
        self.runs = []
        lines = []
        for i in range(80):
            end = self.base + i * 5400 + 120 + (i * 97) % 3000       # about 5 days, several runs in some hours
            kind = "light" if i % 4 == 0 else "heavy"
            r = dict(end=end, i=i, kind=kind, cmd=CMDS[i % 4][0], rc=[0, 1, 0, 124, 0][i % 5], ran=(i * 131) % 4000 + 5,
                     wait=(i * 17) % 300, cores=[2, 4, 8][i % 3], peak=50 + i)
            self.runs.append(r)
            lines.append(end_line(end, i, r["kind"], r["cmd"], "w/%d" % (i % 3), r["rc"], r["ran"], r["wait"], r["cores"], 1.0, r["peak"]))
        self.t0, self.t1 = self.base, int(self.now // H * H) - 86400       # whole hours; the journal goes on after t1
        self.w("events.jsonl", "".join(lines))
        self.serve()

    def rollup(self, by):
        return self.api("/api/rollup?by=%s&from=%d&to=%d" % (by, self.t0, self.t1))

    def test_shape(self):
        d = self.rollup("hour")
        self.assertEqual((d["by"], d["from"], d["to"]), ("hour", self.t0, self.t1))
        keys = {"h", "runs", "fail", "lim", "wait_med", "wait_p90", "ord_ch", "tak_ch", "peak_mb", "cmds"}
        hs = [r["h"] for r in d["rows"]]
        self.assertEqual(hs, sorted(hs))
        self.assertEqual(len(hs), len(set(hs)))
        for r in d["rows"]:
            self.assertTrue(keys <= set(r), r)
            self.assertEqual(r["h"] % H, 0)
            for k, c in r["cmds"].items():
                self.assertRegex(k, r"^[hl] \S")
                self.assertEqual(len(c), 7)
        day = self.rollup("day")
        for r in day["rows"]:
            dt = datetime.datetime.fromtimestamp(r["h"])
            self.assertEqual((dt.hour, dt.minute, dt.second), (0, 0, 0))
        self.assertLessEqual(len(day["rows"]), 8)
        self.assertEqual(self.api("/api/rollup")["by"], "hour")       # the default

    def test_totals_equal_runs_and_oracle(self):
        inside = [r for r in self.runs if self.t0 <= r["end"] < self.t1]
        for by in ("hour", "day"):
            d = self.rollup(by)
            self.assertEqual(sum(r["runs"] for r in d["rows"]), len(inside), by)
            self.assertEqual(sum(r["fail"] for r in d["rows"]), len([r for r in inside if r["rc"] not in (0, 124)]), by)
            self.assertEqual(sum(r["lim"] for r in d["rows"]), len([r for r in inside if r["rc"] == 124]), by)
            self.assertEqual(max(r["peak_mb"] for r in d["rows"]), max(r["peak"] for r in inside), by)
            n = sum(c[0] for r in d["rows"] for c in r["cmds"].values())
            self.assertEqual(n, len(inside), by)
        runs = self.api("/api/runs?per=500&from=%d&to=%d" % (self.t0, self.t1))
        h = self.rollup("hour")
        self.assertEqual(runs["total"], sum(r["runs"] for r in h["rows"]))
        self.assertEqual(self.api("/api/runs?rc=fail&per=500&from=%d&to=%d" % (self.t0, self.t1))["total"], sum(r["fail"] for r in h["rows"]))
        self.assertEqual(self.api("/api/runs?rc=limit&per=500&from=%d&to=%d" % (self.t0, self.t1))["total"], sum(r["lim"] for r in h["rows"]))

    def test_core_hours_hour_equals_day_and_oracle(self):
        hour, day = self.rollup("hour"), self.rollup("day")
        for k in ("ord_ch", "tak_ch"):
            self.assertAlmostEqual(sum(r[k] for r in hour["rows"]), sum(r[k] for r in day["rows"]), 2, k)
        # all runs that started and ended in a window that the rollup fully covers: core-hours of heavy runs
        want = sum(r["cores"] * r["ran"] for r in self.runs if r["kind"] == "heavy" and self.t0 <= r["end"] - r["ran"] and r["end"] < self.t1) / H
        got = sum(r["ord_ch"] for r in hour["rows"])
        self.assertGreaterEqual(got + 0.05, want)
        self.assertLessEqual(got, sum(r["cores"] * r["ran"] for r in self.runs if r["kind"] == "heavy") / H + 0.05)
        for r in hour["rows"]:                       # an hour cannot hold more than 8 cores x 1 h of these runs at once
            self.assertLessEqual(r["tak_ch"], r["ord_ch"] + 0.01)

    # BUG: /api/rollup includes the hour that starts exactly at `to` (h <= t1), so a window [from, to) with aligned edges
    # counts runs that /api/runs (end < to) does not: "yesterday" shows an extra hour (or a "today" bucket by=day)
    def test_window_edge_matches_runs(self):
        with open(os.path.join(self.dir, "events.jsonl"), "a") as f:
            f.write(end_line(self.t1 + 600, 500, run_s=10))                # ends in the hour that starts at `to`
        board._cache.clear()
        board._acache.clear()
        inside = [r for r in self.runs if self.t0 <= r["end"] < self.t1]
        d = self.rollup("hour")
        self.assertEqual(sum(r["runs"] for r in d["rows"]), len(inside))
        self.assertLess(max(r["h"] for r in d["rows"]), self.t1)


# ---------------------------------------------------------------- board writes only metrics/
class WritesOnlyMetrics(BoardBase):
    def start(self, **env):
        self.write_config(metrics_interval=0.2)
        p = subprocess.Popen([sys.executable, BIN, "board", "--port", "0"], env=self.env(**env), cwd=self.tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.stderr.close)
        m = re.match(r"corelocks board: http://127\.0\.0\.1:(\d+)/", p.stdout.readline())
        self.assertTrue(m)
        return p, int(m.group(1))

    def populate(self):
        self.w("events.jsonl", "".join(end_line(time.time() - 600 * i - 30, i) for i in range(5)))
        self.w("events.jsonl.1", end_line(time.time() - 40 * 86400, 99))
        self.w("journal.tsv", "")
        self.now_rec("heavy-1", self.live_pid(), 2)
        self.w("samples-machine-1.jsonl", json.dumps({"ts": time.time() - 3600, "gpu": 10, "gpu_mem": 1048576, "mem_free": 1}) + "\n")

    def hit_everything(self, port):
        for path in ("/", "/api/state", "/api/history?hours=3", "/api/metrics", "/api/rollup?by=day", "/api/runs", "/api/runs.csv",
                     "/api/runs?q=a&sort=-ran&page=2"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            c.request("GET", path)
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual(r.status, 200, path)

    def run_board(self, **env):
        self.populate()
        before = tree(self.dir)
        p, port = self.start(**env)
        self.hit_everything(port)
        return p, port, before

    def test_only_metrics_folder_is_written(self):
        p, port, before = self.run_board()
        md = os.path.join(self.dir, "metrics")
        self.wait_for(lambda: os.path.isdir(md) and any(n.startswith("raw-") for n in os.listdir(md)) and os.path.exists(os.path.join(md, "hour.jsonl")))
        self.hit_everything(port)
        p.terminate()    # by PID: our own process
        p.wait(timeout=20)
        self.assertEqual(tree(self.dir, skip=(md,)), before)
        for n in (".pool.lock", ".last-start", ".log.lock"):
            self.assertFalse(os.path.exists(os.path.join(self.dir, n)))

    def test_nothing_in_the_state_folder_when_metrics_dir_is_elsewhere(self):
        elsewhere = os.path.join(self.tmp, "elsewhere", "m")
        p, port, before = self.run_board(CORELOCKS_METRICS_DIR=elsewhere)
        self.wait_for(lambda: os.path.isdir(elsewhere) and any(n.startswith("raw-") for n in os.listdir(elsewhere)))
        self.hit_everything(port)
        p.terminate()
        p.wait(timeout=20)
        self.assertEqual(tree(self.dir), before)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "metrics")))
        self.assertTrue(os.path.exists(os.path.join(elsewhere, "hour.jsonl")))

    def test_metrics_dir_argument(self):
        self.populate()
        before = tree(self.dir)
        md = os.path.join(self.tmp, "arg-m")
        cfg = self.cfg()
        cfg.v["metrics_interval"] = 0.05
        srv = board.make_server(cfg, self.dir, "127.0.0.1", 0, metrics_dir=md)
        stop = threading.Event()
        t = threading.Thread(target=board.collect_loop, args=(cfg, self.dir, board._store(srv).dir, stop), daemon=True)
        t.start()
        try:
            self.wait_for(lambda: os.path.isdir(md) and any(n.startswith("raw-") for n in os.listdir(md)))
        finally:
            stop.set()
            t.join(10)
            srv.server_close()
        self.assertEqual(tree(self.dir), before)

    def test_sample_import_happens_once_across_starts(self):
        self.populate()
        t = int(time.time()) - 7200
        self.w("samples-machine-1.jsonl", "".join(json.dumps({"ts": t + i, "gpu": 20 + i, "gpu_mem": 1048576, "mem_free": 1}) + "\n" for i in range(5)))
        md = os.path.join(self.tmp, "m-import")
        cfg = self.cfg()
        cfg.v["metrics_interval"] = 0.05

        def start_and_stop():
            stop = threading.Event()
            th = threading.Thread(target=board.collect_loop, args=(cfg, self.dir, md, stop), daemon=True)
            th.start()
            self.wait_for(lambda: metrics.Store(md).raw(time.time() - 5, time.time() + 5))
            stop.set()
            th.join(10)
        start_and_stop()
        imported = lambda: len(metrics.Store(md).raw(t - 1, t + 100))
        self.assertEqual(imported(), 5)
        start_and_stop()
        self.assertEqual(imported(), 5)                    # a restart does not import again
        self.w("samples-2.jsonl", json.dumps({"ts": t + 50, "cpu_busy": 1.0}) + "\n")
        start_and_stop()
        self.assertEqual(imported(), 5)                    # and files that appear later are not picked up


# ---------------------------------------------------------------- hosts
class Hosts(Served):
    def test_foreign_host_is_rejected_on_every_route(self):
        self.w("events.jsonl", end_line(time.time() - 100, 1))
        self.serve()
        paths = ("/", "/api/state", "/api/history", "/api/metrics", "/api/rollup", "/api/runs", "/api/runs.csv", "/api/runs?q=a",
                 "/api/rollup?by=day", "/nope")
        for host in ("evil.com", "mac.tail1.ts.net", "localhost.evil.com", "127.0.0.1.evil.com", "", "evil.com:3004", "[::2]"):
            for path in paths:
                r, b = self.get(path, headers={"Host": host})
                self.assertEqual(r.status, 403, (host, path))
                self.assertNotIn(b"corelocks", b.lower().replace(b"forbidden", b""))
        for host in ("127.0.0.1", "localhost:3004", "LOCALHOST", "[::1]:3004"):
            for path in paths[:-1]:
                self.assertEqual(self.get(path, headers={"Host": host})[0].status, 200, (host, path))

    def test_foreign_host_with_non_get_is_not_served(self):
        self.serve()
        for method in ("POST", "PUT"):
            r, _ = self.get("/api/runs", method, headers={"Host": "evil.com"}, body=b"x")
            self.assertNotEqual(r.status, 200)

    def test_allow_host_applies_to_new_routes(self):
        self.srv = None
        self.serve()
        self.srv.allow_hosts = ["*.example.net"]
        for path in ("/api/runs", "/api/runs.csv", "/api/rollup", "/api/metrics"):
            self.assertEqual(self.get(path, headers={"Host": "a.example.net"})[0].status, 200, path)
            self.assertEqual(self.get(path, headers={"Host": "a.example.net.evil.com"})[0].status, 403, path)


# ---------------------------------------------------------------- the page (static: no node needed)
PAGE = board.page()
SCRIPT = re.search(r"<script>(.*)</script>", PAGE, re.S).group(1)


def dict_keys(src, i):
    """Keys of the JS object literal whose body starts at src[i] (just after its '{'); nested objects as 'a.b'."""
    keys, depth, expect, n = [], 0, True, len(src)
    key_rx = re.compile(r"\s*([A-Za-z_$][\w$]*|'[^']*'|\"[^\"]*\")\s*:")
    while i < n:
        c = src[i]
        if depth == 0 and expect:
            m = key_rx.match(src, i)
            if m:
                k = m.group(1).strip("'\"")
                keys.append(k)
                i = m.end()
                expect = False
                if src[i:].lstrip().startswith("{"):
                    j = src.index("{", i)
                    keys += [k + "." + x for x in dict_keys(src, j + 1)]
                continue
            if c.isspace():
                i += 1
                continue
        if c in "'\"`":
            i += 1
            while src[i] != c:
                i += 2 if src[i] == "\\" else 1
            i += 1
            continue
        if src.startswith("//", i):
            i = src.index("\n", i)
            continue
        if src.startswith("/*", i):
            i = src.index("*/", i) + 2
            continue
        if c in "{([":
            depth += 1
        elif c in "})]":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            expect = True
        i += 1
    return keys


class PageStatic(unittest.TestCase):
    def dictionaries(self):
        a, b = SCRIPT.index("const T={"), None
        ru = SCRIPT.index("ru:{", a) + 4
        en = SCRIPT.index("\nen:{", ru) + 5
        return dict_keys(SCRIPT, ru), dict_keys(SCRIPT, en)

    def test_every_i18n_key_is_in_both_languages(self):
        ru, en = self.dictionaries()
        self.assertGreater(len(ru), 150)
        self.assertEqual(sorted(set(ru) - set(en)), [])
        self.assertEqual(sorted(set(en) - set(ru)), [])
        self.assertEqual(len(ru), len(set(ru)), "duplicate keys in the RU dictionary")
        self.assertEqual(len(en), len(set(en)), "duplicate keys in the EN dictionary")

    def test_every_key_the_page_uses_exists(self):
        ru, _ = self.dictionaries()
        have = set(ru)
        used = set(re.findall(r"\btr\.([A-Za-z_]\w*)", SCRIPT)) | set(re.findall(r'data-t="(\w+)"', PAGE)) | set(re.findall(r"\bT\.(?:ru|en)\.([A-Za-z_]\w*)", SCRIPT))
        used |= set(re.findall(r'data-a="(\w+)"', PAGE))
        missing = sorted(k for k in used if k not in have and k not in ("u",))
        self.assertEqual(missing, [])

    def test_no_external_resources_of_any_kind(self):
        text = PAGE.replace("http://www.w3.org/2000/svg", "")
        self.assertNotRegex(text, r"https?://")
        self.assertNotRegex(PAGE, r"(?i)<link[^>]+rel=[\"']?(stylesheet|preload|prefetch|preconnect)")
        self.assertNotRegex(PAGE, r"(?i)<script[^>]+src=")
        self.assertNotRegex(PAGE, r"(?i)@import|url\(\s*[\"']?(https?:)?//")
        self.assertNotRegex(PAGE, r"(?i)\b(src|href|action)=[\"']//")
        self.assertNotRegex(SCRIPT, r"\b(XMLHttpRequest|WebSocket|EventSource|sendBeacon|importScripts)\b")
        for m in re.finditer(r"fetch\(([^,)]+)", SCRIPT):
            self.assertNotRegex(m.group(1), r"^\s*['\"](https?:)?//")
        # relative API paths: the page also works under a sub-path of a proxy (Tailscale serve)
        for m in re.finditer(r"['\"`](/api/[^'\"`]*)", SCRIPT):
            self.fail("absolute API path: " + m.group(1))

    def test_accounted_is_optional_in_the_script(self):
        # an older queue sends no `accounted`: every use of it sits in a statement that tests it against null
        body = re.sub(r"const T=\{.*?\n\};?\n", "", SCRIPT, flags=re.S)   # the dictionary only names it
        uses = [m.start() for m in re.finditer(r"\.accounted\b", body)]
        self.assertTrue(uses)
        for pos in uses:
            line = body[body.rfind("\n", 0, pos) + 1:body.find("\n", pos)]
            self.assertRegex(line, r"\.accounted\s*(!=|==|!==|===)\s*(null|undefined)", line)

    def test_charts_that_have_no_data_are_hidden_not_failing(self):
        for sec in ("gpusec", "memsec"):
            self.assertIn('id="%s" hidden' % sec, PAGE)
        # reading a series that is not there must not throw: columns are looked up with a fallback
        self.assertRegex(SCRIPT, r"cols(\.\w+|\[[^\]]+\])\s*(\|\||&&|\?)")


# ---------------------------------------------------------------- performance
class Performance(Served):
    N = 200000

    def test_big_journal_runs_and_cache(self):
        now = int(time.time())
        per = self.N // 3
        names = ("events.jsonl.2", "events.jsonl.1", "events.jsonl")
        tpl = ('{"v":1,"ts":"%s","ev":"end","id":"%d","kind":"%s","cores":%s,"cwd":"w/dir%d","cmd":"bash tools/check%d.sh --flag","rc":%d,'
               '"run_s":%d,"wait_s":%d,"cpu_used":1.5,"mem_peak_mb":900}\n')
        k = 0
        for part, name in enumerate(names):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
                for j in range(per):
                    t = now - (self.N - k) * 20          # 20 s apart: 46 days
                    kind = "heavy" if k % 2 else "light"
                    f.write(tpl % (datetime.datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds"), k, kind,
                                   "2" if kind == "heavy" else "null", k % 30, k % 9, [0, 0, 0, 1, 124][k % 5], k % 700, k % 40))
                    k += 1
        self.serve()
        t = time.time()
        d = self.api("/api/runs?per=50")
        cold = time.time() - t
        self.assertEqual(d["total"], per * 3)
        self.assertLess(cold, 6, "first /api/runs over %d runs" % self.N)
        t = time.time()
        d = self.api("/api/runs?per=50&page=2&sort=-ran")
        warm = time.time() - t
        self.assertEqual(d["total"], per * 3)
        self.assertLess(warm, 1.5, "second call (cache)")
        self.assertLess(warm, cold)
        t = time.time()
        d = self.api("/api/runs?rc=fail&kind=heavy&q=dir3&cmd=%s" % quote("tools/check3.sh --flag"))
        self.assertLess(time.time() - t, 3, "a filtered call on the cache")
        self.assertGreater(d["total"], 0)
        t = time.time()
        self.assertEqual(self.get("/api/runs.csv?rc=limit")[0].status, 200)
        self.assertLess(time.time() - t, 6, "csv of 40k rows")
        t = time.time()
        r = self.api("/api/rollup?by=day&from=%d&to=%d" % (now - 60 * 86400, now))
        self.assertLess(time.time() - t, 8, "rollup over the whole journal")
        self.assertEqual(sum(x["runs"] for x in r["rows"]), per * 3)


if __name__ == "__main__":
    unittest.main()
