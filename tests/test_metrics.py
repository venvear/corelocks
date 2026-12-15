"""Machine metrics and the long-term store (corelocks/metrics.py): parsers on real tool output, snapshots, hourly summaries."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from corelocks import board, metrics, procs  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fx(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


H = 3600
T0 = 1_700_000_000 // H * H     # an hour boundary


def row(end, ran, wait=0, rc=0, kind="heavy", cmd="bash tools/a.sh", cores=2, used=1.0, peak=100, i=1):
    return [end, "%s-%d" % (kind, i), wait, ran, rc, "", "w/x", cmd, cores if kind == "heavy" else None, used, peak]


class Parsers(unittest.TestCase):
    def test_gpu(self):
        g = metrics.parse_gpu(fx("ioreg_accelerator.txt"))
        self.assertEqual((g["gpu"], g["gpu_render"], g["gpu_mem"]), (57, 57, 926))
        self.assertIsNone(metrics.parse_gpu(""))
        self.assertIsNone(metrics.parse_gpu("nothing here"))

    def test_gpu_clients_sum_per_pid(self):
        c = metrics.parse_gpu_clients(fx("ioreg_agx_clients.txt"))
        self.assertEqual(c[424], 2 * (12917365333625 + 9292166))   # two clients, two usage entries in one
        self.assertEqual(c[718], 2530171500)
        self.assertEqual(metrics.parse_gpu_clients(""), {})

    def test_vm_stat(self):
        v = metrics.parse_vm_stat(fx("vm_stat.txt"))
        mb = 16384 / 1048576
        self.assertEqual(v, {"mf": round((870231 + 94804) * mb), "ma": round((1432363 + 1379093) * mb),
                             "mw": round(287443 * mb), "mc": round(69865 * mb)})
        self.assertIsNone(metrics.parse_vm_stat("garbage"))

    def test_swap_and_meminfo(self):
        self.assertEqual(metrics.parse_swap(fx("swapusage.txt")), (3816, 5120))
        self.assertIsNone(metrics.parse_swap(""))
        m = metrics.parse_meminfo(fx("proc_meminfo.txt"))
        self.assertEqual((m["mt"], m["mf"], m["ma"], m["sw"], m["swt"]), (32000, 16000, 16000, 1024, 2048))
        self.assertIsNone(metrics.parse_meminfo(""))


class Sampling(unittest.TestCase):
    TABLE = {1: (0, 10.0, 100.0, "init"), 2: (1, 150.0, 300.0, "job"), 3: (2, 50.0, 200.0, "child"), 4: (1, 100.0, 50.0, "other")}
    KIDS = {0: [1], 1: [2, 4], 2: [3]}

    def fake(self, gpu_ns):
        def out(cmd):
            if cmd[0] == "ioreg" and "IOAccelerator" in cmd:
                return fx("ioreg_accelerator.txt")
            if cmd[0] == "ioreg":
                return '+-o X\n {\n "AppUsage" = ({"accumulatedGPUTime"=%d})\n "IOUserClientCreator" = "pid 3, child"\n }\n' % gpu_ns
            if cmd[0] == "vm_stat":
                return fx("vm_stat.txt")
            if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
                return "68719476736\n"
            if cmd[:2] == ["sysctl", "-n"]:
                return fx("swapusage.txt")
            return ""
        return out

    def test_queue_share_of_gpu_and_cpu(self):
        s = metrics.Sampler()
        with mock.patch.object(metrics.sys, "platform", "darwin"), mock.patch.object(procs, "free_pct", lambda: 40):
            with mock.patch.object(procs, "_out", self.fake(1_000_000_000)):
                a = s.sample(self.TABLE, self.KIDS, [2], now=1000.0)
            with mock.patch.object(procs, "_out", self.fake(2_500_000_000)):
                b = s.sample(self.TABLE, self.KIDS, [2], now=1010.0)
        self.assertNotIn("qgpu", a)               # the first snapshot has nothing to compare with
        self.assertEqual(b["qgpu"], 57.0)         # the queue's pid is the only one that grew: all of the GPU load is its
        self.assertEqual((b["cpu"], b["qcpu"], b["qm"]), (3.1, 2.0, 500))   # the job and its child; "other" is not ours
        self.assertEqual((b["gpu"], b["mt"], b["sw"], b["swt"], b["fp"]), (57, 65536, 3816, 5120, 40))

    def test_queue_share_never_exceeds_the_total(self):
        def out(clients):
            def f(cmd):
                if "IOAccelerator" in cmd:
                    return fx("ioreg_accelerator.txt")
                if cmd[0] == "ioreg":
                    return "".join('+-o X\n {\n "AppUsage" = ({"accumulatedGPUTime"=%d})\n "IOUserClientCreator" = "pid %d, p"\n }\n' % (ns, pid)
                                   for pid, ns in clients.items())
                return ""
            return f
        s = metrics.Sampler()
        with mock.patch.object(metrics.sys, "platform", "darwin"), mock.patch.object(procs, "free_pct", lambda: 50):
            with mock.patch.object(procs, "_out", out({3: 100, 9: 100, 8: 50})):
                s.sample(self.TABLE, self.KIDS, [2], now=1.0)
            # pid 3 (ours) grew by 100, pid 9 by 300, pid 7 is new and counts whole (100), pid 8 vanished
            with mock.patch.object(procs, "_out", out({3: 200, 9: 400, 7: 100})):
                r = s.sample(self.TABLE, self.KIDS, [2], now=11.0)
        self.assertEqual(r["qgpu"], round(57 * 100 / 500, 1))
        self.assertLessEqual(r["qgpu"], r["gpu"])

    def test_no_ioreg_means_no_gpu(self):
        with mock.patch.object(metrics.sys, "platform", "darwin"), mock.patch.object(procs, "_out", lambda c: ""), \
                mock.patch.object(procs, "free_pct", lambda: 100):
            r = metrics.Sampler().sample(self.TABLE, self.KIDS, [2], now=5.0)
        for k in ("gpu", "gm", "qgpu", "mt", "mw", "sw"):
            self.assertNotIn(k, r)
        self.assertEqual(r["qm"], 500)


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="corelocks-metrics.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.st = metrics.Store(os.path.join(self.tmp, "metrics"))

    def test_raw_append_read_and_prune(self):
        now = time.time()
        old = now - 10 * 86400
        for t in (old, now - 5, now):
            self.st.append({"t": t, "cpu": 1.0})
        self.assertEqual(len(self.st.raw(now - 60, now + 1)), 2)
        self.st.prune(8, now)
        self.assertEqual(len(self.st.raw(old - 1, now + 1)), 2)   # the file of the old day is gone
        self.assertEqual(len([n for n in os.listdir(self.st.dir) if n.startswith("raw-")]), 1)

    def test_run_hours_spread_core_seconds(self):
        # a run of 90 min that ended 30 min into the third hour, 4 cores ordered, 2 used
        end = T0 + 2 * H + 1800
        rows = [row(end, 5400, wait=60, cores=4, used=2.0, peak=500), row(end + 5, 10, rc=1, kind="light", cmd="bash x.sh", peak=7)]
        h = metrics.run_hours(rows, board.cmd_key)
        self.assertEqual([h[T0 + i * H]["ord_ch"] for i in (1, 2)], [4.0, 2.0])
        self.assertEqual(h[T0 + H]["tak_ch"], 2.0)
        last = h[T0 + 2 * H]
        self.assertEqual((last["runs"], last["fail"], last["lim"], last["peak_mb"], last["wait_med"]), (2, 1, 0, 500, 0))
        self.assertEqual(last["cmds"]["h tools/a.sh"][:3], [1, 1800, 1800])
        self.assertEqual(last["cmds"]["l x.sh"][0], 1)
        self.assertEqual(h[T0 + H]["runs"], 0)    # counts belong to the hour the run ended in

    def test_maintain_backfills_then_adds_machine_stats(self):
        now = T0 + 5 * H + 100
        rows = [row(T0 + 600, 300), row(T0 + H + 600, 300, rc=124), row(T0 + 3 * H + 10, 20, rc=2, i=2)]
        self.st.maintain(rows, board.cmd_key, now)
        hs = {r["h"]: r for r in self.st.hours()}
        self.assertEqual(sorted(hs), [T0, T0 + H, T0 + 2 * H, T0 + 3 * H])   # T0+2H: the last 10 s of the run that ended in the next hour
        self.assertEqual((hs[T0 + H]["lim"], hs[T0 + 3 * H]["fail"]), (1, 1))
        # machine snapshots of one hour appear in its summary, the rest is kept
        for i, v in enumerate((10, 20, 30, 40, 50, 60, 70, 80, 90, 100)):
            self.st.append({"t": T0 + 60 * i, "gpu": v})
        self.st.maintain(rows, board.cmd_key, now)
        hs = {r["h"]: r for r in self.st.hours()}
        self.assertEqual(hs[T0]["m"]["gpu"], [55.0, 90, 100])
        self.assertEqual(hs[T0]["runs"], 1)
        self.assertNotIn("m", hs[T0 + H])
        self.assertNotIn(T0 + 4 * H, hs)   # an hour without runs is not written
        # the journal rotated away: an old hour keeps its stored numbers
        self.st.maintain([row(T0 + 3 * H + 10, 20, rc=2, i=2)], board.cmd_key, now)
        self.assertEqual({r["h"]: r for r in self.st.hours()}[T0 + H]["lim"], 1)

    def test_rollup_by_day_merges_and_includes_the_running_hour(self):
        now = T0 + 2 * H + 50
        rows = [row(T0 + 10, 100, used=1.0), row(T0 + H + 10, 100, used=3.0), row(now - 5, 10)]
        self.st.maintain(rows, board.cmd_key, now)
        self.st.append({"t": now - 30, "cpu": 4.0})
        hours = self.st.rollup(rows, board.cmd_key, T0, now, "hour", now)
        self.assertEqual([r["h"] for r in hours], [T0, T0 + H, T0 + 2 * H])
        self.assertEqual(hours[-1]["m"]["cpu"][0], 4.0)
        day = self.st.rollup(rows, board.cmd_key, T0, now, "day", now)
        self.assertTrue(1 <= len(day) <= 2)
        self.assertEqual(sum(d["runs"] for d in day), 3)
        c = [d["cmds"]["h tools/a.sh"] for d in day]
        self.assertEqual(sum(x[0] for x in c), 3)

    def test_series_buckets_and_none(self):
        t = T0 + 100.0
        for i in range(6):
            self.st.append({"t": t + 10 * i, "cpu": float(i), "gpu": None})
        s = self.st.series(t - 50, t + 100)
        self.assertEqual(s["step"], 10)
        self.assertNotIn("gpu", s["cols"])
        cols = s["cols"]["cpu"]
        self.assertEqual([v for v in cols if v is not None], [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertIsNone(cols[0])
        long = self.st.series(t - 30 * 86400, t + 100)    # beyond 8 days: from the hourly summaries
        self.assertEqual(long["step"], H)

    def test_hour_file_is_written_through_unique_temp_files(self):
        self.st.maintain([row(T0 + 600, 30)], board.cmd_key, T0 + 3 * H)
        self.assertEqual([n for n in os.listdir(self.st.dir) if n.endswith(".tmp")], [])
        seen = []
        real = os.replace
        with mock.patch.object(metrics.os, "replace", lambda a, b: (seen.append(a), real(a, b))[1]):
            self.st.maintain([row(T0 + 600, 30), row(T0 + H + 600, 30)], board.cmd_key, T0 + 3 * H)
        self.assertNotEqual(os.path.basename(seen[0]), "hour.jsonl.tmp")

    def test_second_importer_skips(self):
        state = os.path.join(self.tmp, "state2")
        os.makedirs(state)
        with open(os.path.join(state, "samples-1.jsonl"), "w") as f:
            f.write(json.dumps({"ts": T0, "cpu_busy": 1, "run": []}) + "\n")
        os.makedirs(self.st.dir)
        open(os.path.join(self.st.dir, "imported.json"), "w").close()    # another board started first
        self.assertEqual(self.st.import_samples(state), 0)
        self.assertEqual(self.st.raw(0, T0 + 10), [])

    def test_raw_stats_roll_up_without_any_run(self):
        now = time.time()
        old = now - 3 * 86400
        self.st.append({"t": old, "gpu": 50.0})
        self.st.maintain([], board.cmd_key, now)
        hs = self.st.hours()
        self.assertEqual(len(hs), 1)
        self.assertEqual(hs[0]["m"]["gpu"][0], 50.0)

    def test_import_samples_once(self):
        state = os.path.join(self.tmp, "state")
        os.makedirs(state)
        with open(os.path.join(state, "samples-machine-1.jsonl"), "w") as f:
            f.write(json.dumps({"ts": T0, "gpu": 40, "gpu_render": 39, "gpu_mem": 1048576 * 100, "mem_free": 1000, "mem_active": 2000,
                                "mem_inactive": 3000, "mem_spec": 100, "mem_wired": 400, "mem_compressed": 50, "swap_used": 12.4, "load": 1}) + "\nnot json\n")
        with open(os.path.join(state, "samples-1.jsonl"), "w") as f:
            f.write(json.dumps({"ts": T0 + 5, "cpu_busy": 3.5, "free_mem": 77, "used_cores": 4,
                                "run": [{"taken": 1.5, "mem": 200}, {"taken": 0.5, "mem": 100}]}) + "\n")
        self.assertEqual(self.st.import_samples(state), 2)
        self.assertEqual(self.st.import_samples(state), 0)          # once
        a, b = self.st.raw(T0 - 1, T0 + 10)
        self.assertEqual((a["gpu"], a["gm"], a["mf"], a["ma"], a["mt"], a["sw"]), (40, 100, 1100, 5000, 6550, 12))
        self.assertEqual((b["cpu"], b["qcpu"], b["qm"], b["fp"], b["od"]), (3.5, 2.0, 300, 77, 4))


if __name__ == "__main__":
    unittest.main()
