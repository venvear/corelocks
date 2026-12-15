"""Acceptance tests: written from the plan's "done when" list, not from the implementation.

Profiles, command keys, admission by estimate (real CLI runs), record format, live accounting, profiles.json and the
legacy bash scripts that still read the records."""
import glob
import json
import os
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

from corelocks import adapt, journal, pool, procs, runner
from corelocks.config import Config
from tests.base import Base, ROOT


class AdaptBase(Base):
    pool = 16

    def setUp(self):
        super().setUp()
        self.write_config(adaptive="on", load_gate="false", cores_max=16, adapt_warmup=300)
        os.makedirs(self.dir, exist_ok=True)

    def tearDown(self):
        for p in self.procs:  # stop our wrappers gently so their `sleep` children go away too
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        super().tearDown()

    def cfg(self):
        return Config(os.path.join(self.tmp, "config.ini"))

    def seed(self, key, value, n=3, run_s=60):
        cfg = self.cfg()
        for _ in range(n):
            adapt.record(cfg, self.dir, key, value, run_s, 0)

    def started(self, n):
        return self.wait_for(lambda: len(self.ev("start")) >= n and self.ev("start"))

    def record_text(self, cmd_part):
        def f():
            for p in glob.glob(os.path.join(self.dir, "now", "heavy-*")):
                t = self.read(p)
                if cmd_part in t and len(t.split("\t")) >= 7:
                    return t
        return self.wait_for(f)


class Key(unittest.TestCase):
    k = staticmethod(adapt.cmd_key)

    def test_different_arguments_different_keys(self):
        k = self.k
        keys = {k("tools/shots.sh suite:countries check"), k("tools/shots.sh suite:fruits check"),
                k("tools/shots.sh suite:countries check --full"), k("tools/shots.sh suite:countries"),
                k("tools/other.sh suite:countries check")}
        self.assertEqual(len(keys), 5)
        self.assertNotEqual(k("tools/x.sh --a"), k("tools/x.sh --b"))
        self.assertEqual(k("tools/x.sh --b --a"), k("tools/x.sh --a --b"))  # flag order does not matter

    def test_same_script_from_other_worktrees_one_key(self):
        k = self.k
        same = ["/home/u/work/proj/worktrees/a/tools/x.py", "tools/x.py", "bash tools/x.py",
                "python3 -u /w/worktrees/wt-a/tools/x.py", "-I /elsewhere/tools/x.py",
                "/usr/bin/python3 tools/x.py", "env FOO=1 bash /a/b/tools/x.py"]
        keys = {k(c) for c in same}
        # `env FOO=1` carries an assignment, which is part of the command's identity; everything else is one key
        self.assertEqual(len({k(c) for c in same[:-1]}), 1, keys)
        self.assertEqual(k("tools/x.py"), "tools/x.py")

    def test_masked_secrets_do_not_leak_into_keys(self):
        cfg = Config(os.devnull)
        secrets = ["s3cretvalue", "hunter2", "tok-123456"]
        cmds = [["TOKEN=s3cretvalue", "tools/x.sh"], ["tools/x.sh", "--password=hunter2"],
                ["tools/x.sh", "--api-key", "s3cretvalue"], ["tools/x.sh", "https://u:hunter2@host/p"],
                ["API_SECRET=tok-123456", "bash", "tools/x.sh", "--token", "tok-123456", "go"],
                ["curl", "-H", "Authorization: Bearer tok-123456", "http://h/x"]]
        for argv in cmds:
            key = adapt.cmd_key(journal.cmd_text(argv, cfg))  # what the runner passes: the masked text
            for s in secrets:
                self.assertNotIn(s, key, argv)
        # and the same command with different secrets is one key (the secret never decides the profile)
        a = adapt.cmd_key(journal.cmd_text(["tools/x.sh", "--api-key", "aaa"], cfg))
        b = adapt.cmd_key(journal.cmd_text(["tools/x.sh", "--api-key", "bbb"], cfg))
        self.assertEqual(a, b)


class Profile(AdaptBase):
    def est(self, key="k", ordered=6, argv=()):
        return adapt.estimate(self.cfg(), self.dir, key, ordered, list(argv))

    def test_down_6_to_stable_2(self):
        cfg = self.cfg()
        for _ in range(7):
            adapt.record(cfg, self.dir, "k", 6.0, 60, 0)
        self.assertEqual(self.est(), (6, "profile"))
        steps = 0
        while self.est()[0] != 2:
            adapt.record(cfg, self.dir, "k", 2.0, 60, 0)
            steps += 1
            self.assertLessEqual(steps, 7)
        self.assertLessEqual(steps, 5)  # falling is slower than rising, but not slow
        for _ in range(7):
            adapt.record(cfg, self.dir, "k", 2.0, 60, 0)
        self.assertEqual(self.est(), (2, "profile"))

    def test_up_2_to_stable_5_within_three_runs(self):
        cfg = self.cfg()
        for _ in range(7):
            adapt.record(cfg, self.dir, "k", 2.0, 60, 0)
        self.assertEqual(self.est(), (2, "profile"))
        adapt.record(cfg, self.dir, "k", 5.0, 60, 0)
        self.assertEqual(self.est()[0], 2)  # one run is not a trend
        for _ in range(2):
            adapt.record(cfg, self.dir, "k", 5.0, 60, 0)
        self.assertEqual(self.est(), (5, "profile"))

    def test_single_outlier_moves_nothing(self):
        cfg = self.cfg()
        for _ in range(7):
            adapt.record(cfg, self.dir, "k", 3.0, 60, 0)
        for odd in (12.0, 0.1):
            adapt.record(cfg, self.dir, "k", odd, 60, 0)
            self.assertEqual(self.est(), (3, "profile"), odd)

    def test_estimate_is_capped_by_pool_and_at_least_one(self):
        self.seed("big", 40.0, 7)
        self.seed("tiny", 0.0, 7)
        self.assertEqual(self.est("big"), (16, "profile"))
        self.assertEqual(self.est("tiny"), (1, "profile"))

    def test_too_few_runs_use_the_order(self):
        self.seed("k", 1.0, 2)  # adapt_min_runs is 3
        self.assertEqual(self.est("k", 5), (5, "order"))
        self.assertEqual(self.est("never-seen", 4), (4, "order"))

    def test_too_few_runs_use_cores_table_in_a_real_run(self):
        self.cores = {"*sleep 1*": "3"}
        self.write_config()
        self.seed("sleep 1", 1.0, 2)
        self.assertEqual(self.cl("heavy", "--", "sleep", "1").returncode, 0)
        s = self.ev("start")[0]
        self.assertEqual((s["est"], s["est_src"]), (3, "order"))
        self.seed("sleep 1", 1.0, 1)  # the third run: the profile takes over
        self.assertEqual(self.cl("heavy", "--", "sleep", "1").returncode, 0)
        s = self.ev("start")[1]
        self.assertEqual((s["est"], s["est_src"]), (1, "profile"))

    def test_pinned_never_changes(self):
        self.cores = {"*sleep 1*": "4!"}
        self.write_config()
        self.seed("sleep 1", 1.0, 7)
        self.assertEqual(self.est("sleep 1", 2, ["sleep", "1"]), (4, "pinned"))
        for v in (9.0, 9.0, 9.0, 9.0):
            adapt.record(self.cfg(), self.dir, "sleep 1", v, 60, 0)
        self.assertEqual(self.est("sleep 1", 2, ["sleep", "1"]), (4, "pinned"))
        self.assertEqual(self.cl("heavy", "--", "sleep", "1").returncode, 0)
        s = self.ev("start")[0]
        self.assertEqual((s["est"], s["est_src"]), (4, "pinned"))

    def test_failed_and_short_runs_are_not_recorded(self):
        cfg = self.cfg()
        adapt.record(cfg, self.dir, "k", 5.0, 60, 1)    # failed
        adapt.record(cfg, self.dir, "k", 5.0, 60, 137)  # killed
        adapt.record(cfg, self.dir, "k", 5.0, 9, 0)     # shorter than adapt_min_run_s (10)
        self.assertNotIn("k", adapt.load(cfg, self.dir))
        adapt.record(cfg, self.dir, "k", 5.0, 10, 0)
        self.assertEqual(adapt.load(cfg, self.dir)["k"]["runs"], [5.0])

    def test_failed_and_short_runs_in_real_runs(self):
        self.write_config(adapt_min_run_s=0)
        self.assertEqual(self.cl("run", "--cores", "1", "--", "sh", "-c", "sleep 1; exit 3").returncode, 3)
        self.assertEqual(adapt.load(self.cfg(), self.dir), {})  # failed
        self.write_config(adapt_min_run_s=10)
        self.assertEqual(self.cl("run", "--cores", "1", "--", "sleep", "1").returncode, 0)
        self.assertEqual(adapt.load(self.cfg(), self.dir), {})  # too short

    def test_rebuild_ignores_failed_short_and_prefers_acc_avg(self):
        cfg = self.cfg()
        end = dict(id="1", kind="heavy", cores=6, cwd="a/b", cmd="bash tools/z.sh", wait_s=0)
        journal.write(self.dir, cfg, "end", rc=0, run_s=60, cpu_used=1.0, acc_avg=3.0, **end)
        journal.write(self.dir, cfg, "end", rc=0, run_s=60, cpu_used=2.0, **end)          # no acc_avg: never used
        journal.write(self.dir, cfg, "end", rc=1, run_s=60, cpu_used=9.0, acc_avg=9.0, **end)
        journal.write(self.dir, cfg, "end", rc=0, run_s=2, cpu_used=9.0, acc_avg=9.0, **end)
        journal.write(self.dir, cfg, "end", rc=0, run_s=60, cpu_used=None, **end)
        self.assertEqual(adapt.rebuild(cfg, self.dir)["tools/z.sh"]["runs"], [3.0])

    def test_live_use_recorded_in_a_real_run(self):
        self.write_config(adapt_min_run_s=1, adapt_warmup=0, adapt_window=1, adaptive="observe")
        fake = lambda pids: (300.0, 1)  # the tree "uses" 3 cores while the real cpu time is ~0
        with mock.patch.object(procs, "usage", fake), mock.patch.dict(os.environ, clear=False):
            os.environ.pop("CORELOCKS_JOB", None)
            os.environ.pop("SLOT_ID", None)
            rc = runner.run(self.cfg(), pool.State(self.dir), "heavy", 1, ["sleep", "5"])
        self.assertEqual(rc, 0)
        end = self.ev("end")[0]
        runs = adapt.load(self.cfg(), self.dir)["sleep 5"]["runs"]
        self.assertEqual((end["use_avg"], runs), (3.0, [3.0]))     # what it used, not what it was accounted for
        self.assertGreater(end["use_avg"], end["cpu_used"] + 1)
        self.assertEqual(end["acc_max"], 4)                        # ceil(3 + headroom): the reserve stays out of the profile
        self.assertEqual(adapt.rebuild(self.cfg(), self.dir)["sleep 5"]["runs"], [3.0])


class Records(AdaptBase):
    def make(self, name, text, hold=True):
        os.makedirs(os.path.join(self.dir, "now"), exist_ok=True)
        path = os.path.join(self.dir, "now", name)
        self.put(path, text)
        if hold:
            fd = pool.flock_open(path, timeout=2)
            self.addCleanup(os.close, fd)
        return path

    def test_set_acc_keeps_size_and_never_shows_a_short_file(self):
        path = self.make("heavy-1-1", "1\t0\td\t-\tL\tsome cmd\t04\t06\n")
        n = os.path.getsize(path)
        bad, stop, reads = [], threading.Event(), [0]

        def reader():
            while not stop.is_set():
                with open(path) as fh:
                    t = fh.read()
                reads[0] += 1
                f = t.split("\t")
                if len(t) != n or not t.endswith("\n") or len(f) != 8:
                    bad.append(t)
                    return
                _, rec = pool._rec_fields("heavy-1-1", False, t.rstrip("\n").split("\t"))
                if not 1 <= int(rec["cores"]) <= 99 or rec["ordered"] != 6:
                    bad.append(t)
                    return

        th = threading.Thread(target=reader)
        th.start()
        try:
            for i in range(4000):
                pool.set_acc(path, 1 + i % 99, "on")
        finally:
            stop.set()
            th.join(10)
        self.assertEqual(bad, [])
        self.assertGreater(reads[0], 50)
        self.assertEqual(os.path.getsize(path), n)

    def test_observe_mode_rewrites_field_9_and_keeps_field_7(self):
        path = self.make("heavy-1-1", "1\t0\td\t-\tL\tcmd\t14\t14\t09\n")
        n = os.path.getsize(path)
        pool.set_acc(path, 3, "observe")
        f = self.read(path).rstrip("\n").split("\t")
        self.assertEqual((f[6], f[7], f[8], os.path.getsize(path)), ("14", "14", "03", n))

    def test_live_record_has_two_digit_fields(self):
        self.seed("sleep 20", 1.0, 3)
        self.bg("run", "--cores", "6", "--", "sleep", "20")
        f = self.record_text("sleep 20").rstrip("\n").split("\t")
        self.assertEqual((f[6], f[7]), ("01", "06"))
        self.assertEqual(len(f), 8)
        self.assertEqual(f[5], "sleep 20")

    def test_old_and_new_records_mix_in_the_sum(self):
        me = os.getpid()
        self.make("heavy-%d" % me, "%d\t1\td\t-\t-\tcmd\t3\n" % me, hold=False)           # bash era, alive by pid
        self.make("heavy-5-1", "5\t1\td\t-\tL\tcmd\t4\n")                                  # an older queue version
        self.make("heavy-6-1", "6\t1\td\t-\tL\tcmd\t02\t06\n")                             # new: accounted 2, ordered 6
        self.make("heavy-7-1", "7\t1\td\t-\tL\tcmd\t14\t14\t09\n")                         # observe: field 7 = order
        st = pool.State(self.dir)
        recs = {r["name"]: r for r in pool.running(st, "heavy")}
        self.assertEqual(len(recs), 4)
        self.assertEqual([recs[n]["ordered"] for n in ("heavy-%d" % me, "heavy-5-1", "heavy-6-1", "heavy-7-1")],
                         [3, 4, 6, 14])
        self.assertEqual(pool.cores_used(st), 3 + 4 + 2 + 14)
        # the CLI agrees
        j = {r["name"]: r for r in self.status()["running"]}
        self.assertEqual(j["heavy-6-1"]["accounted"], 2)
        self.assertEqual(j["heavy-6-1"]["cores"], 6)
        self.assertEqual(j["heavy-5-1"]["accounted"], 4)
        self.assertEqual(j["heavy-7-1"]["accounted"], 9)
        self.assertEqual(self.status()["machine"]["cores_used"], 3 + 4 + 2 + 9)

    def test_bash_era_record_without_cores_counts_two(self):
        me = os.getpid()
        self.make("heavy-%d" % me, "%d\t1\td\t-\t-\tcmd\n" % me, hold=False)
        self.assertEqual(pool.cores_used(pool.State(self.dir)), 2)


class Admission(AdaptBase):
    def test_14_ordered_9_accounted_small_job_starts_at_once(self):
        self.seed("sleep 30", 9.0)
        self.seed("sleep 1", 1.0)
        self.bg("run", "--cores", "14", "--", "sleep", "30")
        f = self.record_text("sleep 30").split("\t")
        self.assertEqual((f[6], f[7].strip()), ("09", "14"))  # ordered 14, accounted 9
        t0 = time.time()
        self.bg("run", "--cores", "3", "--", "sleep", "1")
        s = self.wait_for(lambda: self.ev("start", "sleep 1"))[0]
        self.assertEqual((s["est"], s["est_src"], s["used_at_start"]), (1, "profile", 9))
        self.assertLess(s["wait_s"], 2)
        self.assertFalse(s["over"])
        self.assertLess(time.time() - t0, 5)

    def test_14_accounted_14_small_job_also_starts(self):  # the second example: 14 + 1 <= 16
        self.seed("sleep 1", 1.0)
        self.bg("run", "--cores", "14", "--", "sleep", "30")
        self.started(1)
        self.bg("run", "--cores", "3", "--", "sleep", "1")
        s = self.wait_for(lambda: self.ev("start", "sleep 1"))[0]
        self.assertEqual((s["est"], s["used_at_start"]), (1, 14))

    def test_accounted_16_and_profile_3_waits_and_overcommit_is_bounded(self):
        self.seed("sleep 20", 2.0)
        self.seed("sleep 21", 1.0)
        self.seed("sleep 22", 3.0)
        holder = self.bg("run", "--cores", "16", "--", "sleep", "30")
        self.started(1)
        self.bg("run", "--cores", "9", "--", "sleep", "22")   # profile 3: 16 + 3 > 16 + 2
        self.bg("run", "--cores", "9", "--", "sleep", "20")   # profile 2: 16 + 2 = 18, exactly the bound
        b = self.wait_for(lambda: self.ev("start", "sleep 20"))[0]
        self.assertEqual((b["est"], b["used_at_start"], b["over"]), (2, 16, True))
        self.bg("run", "--cores", "9", "--", "sleep", "21")   # profile 1: 18 + 1 is over the bound
        self.wait_for(lambda: len(self.ev("queued")) == 4)
        time.sleep(1.5)
        self.assertEqual(self.ev("start", "sleep 21"), [])
        self.assertEqual(self.ev("start", "sleep 22"), [])
        self.assertEqual(self.status()["machine"]["cores_used"], 18)  # never above pool + overcommit
        holder.terminate()  # the big one ends: 2 left, the waiting ones now fit
        self.wait_for(lambda: self.ev("start", "sleep 21") and self.ev("start", "sleep 22"))

    def test_waiter_older_than_fair_after_is_not_overtaken(self):
        self.write_config(fair_after=2)
        holder = self.bg("run", "--cores", "16", "--", "sleep", "29")
        self.started(1)
        self.bg("run", "--cores", "6", "--", "sleep", "30")   # 16 + 6 > 18: waits
        self.wait_for(lambda: self.ev("queued", "sleep 30"))
        time.sleep(3)                                          # now older than fair_after
        self.bg("run", "--cores", "1", "--", "sleep", "31")   # 16 + 1 fits, but it must not overtake
        self.wait_for(lambda: self.ev("queued", "sleep 31"))
        time.sleep(1.5)
        self.assertEqual(self.ev("start", "sleep 31"), [])
        holder.terminate()
        self.wait_for(lambda: self.ev("start", "sleep 31"))
        order = [e["cmd"] for e in self.ev("start")]
        self.assertLess(order.index("sleep 30"), order.index("sleep 31"))

    def test_young_waiter_is_overtaken(self):  # the control for the test above
        self.bg("run", "--cores", "16", "--", "sleep", "29")
        self.started(1)
        self.bg("run", "--cores", "6", "--", "sleep", "30")
        self.wait_for(lambda: self.ev("queued", "sleep 30"))
        self.bg("run", "--cores", "1", "--", "sleep", "31")
        self.wait_for(lambda: self.ev("start", "sleep 31"))
        self.assertEqual(self.ev("start", "sleep 30"), [])

    def test_low_free_memory_blocks_everybody(self):
        self.write_config(heavy_min_free_pct=30)
        self.seed("sleep 1", 1.0)
        free = os.path.join(self.tmp, "free")
        self.put(free, "20")
        env = {"CORELOCKS_FREE_PCT_FILE": free}
        p = self.bg("run", "--cores", "1", "--", "sleep", "1", env=env)
        self.bg("run", "--cores", "1", "--", "sleep", "2", env=env)
        self.wait_for(lambda: len(self.ev("wait_mem")) == 2)
        time.sleep(1.5)
        self.assertEqual(self.ev("start"), [])
        self.put(free, "80")
        self.wait_for(lambda: len(self.ev("start")) == 2)
        self.assertEqual(p.wait(10), 0)

    def test_load_gate_waits_and_logs_once(self):
        self.write_config(load_gate="true")
        busy = os.path.join(self.tmp, "busy")
        self.put(busy, "30")
        env = {"CORELOCKS_BUSY_FILE": busy}
        self.bg("run", "--cores", "1", "--", "sleep", "1", env=env)
        self.wait_for(lambda: self.ev("wait_load"))
        time.sleep(1.5)  # many polls later: still one event, still not started
        self.assertEqual(len(self.ev("wait_load")), 1)
        self.assertEqual(self.ev("start"), [])
        self.put(busy, "0")
        self.wait_for(lambda: self.ev("start"))

    def test_load_gate_open_when_machine_is_quiet(self):
        self.write_config(load_gate="true")
        busy = os.path.join(self.tmp, "busy")
        self.put(busy, "5")
        self.bg("run", "--cores", "1", "--", "sleep", "1", env={"CORELOCKS_BUSY_FILE": busy})
        self.wait_for(lambda: self.ev("start"))
        self.assertEqual(self.ev("wait_load"), [])

    def test_observe_keeps_old_decision_and_logs_would_once(self):
        self.write_config(adaptive="observe")
        self.seed("sleep 30", 9.0)
        self.seed("sleep 1", 1.0)
        self.bg("run", "--cores", "14", "--", "sleep", "30")
        f = self.record_text("sleep 30").rstrip("\n").split("\t")
        self.assertEqual((f[6], f[7], f[8]), ("14", "14", "09"))   # old admission counts the order
        p = self.bg("run", "--cores", "3", "--", "sleep", "1")      # 14 + 3 > 16: the old logic waits
        self.wait_for(lambda: self.ev("adapt_would"))
        time.sleep(1.5)
        self.assertEqual(len(self.ev("adapt_would")), 1)
        self.assertEqual(len(self.ev("start")), 1)
        w = self.ev("adapt_would")[0]
        self.assertEqual((w["order"], w["est"], w["used"], w["used_acc"]), (3, 1, 14, 9))
        self.assertIsNone(p.poll())

    def test_observe_does_not_log_would_when_old_logic_also_waits(self):
        self.write_config(adaptive="observe")
        self.bg("run", "--cores", "16", "--", "sleep", "30")
        self.started(1)
        self.seed("sleep 1", 3.0)
        self.bg("run", "--cores", "3", "--", "sleep", "1")  # accounted 16 + 3 > 18 as well
        self.wait_for(lambda: self.ev("queued", "sleep 1"))
        time.sleep(1.2)
        self.assertEqual(self.ev("adapt_would"), [])

    def test_off_is_the_old_behaviour(self):
        self.write_config(adaptive="off", load_gate="true")
        self.seed("sleep 1", 1.0)
        busy = os.path.join(self.tmp, "busy")
        self.put(busy, "99")  # the load gate belongs to adaptive = on only
        env = {"CORELOCKS_BUSY_FILE": busy}
        self.bg("run", "--cores", "14", "--", "sleep", "30", env=env)
        t = self.record_text("sleep 30")
        self.assertEqual(t.rstrip("\n").split("\t")[6:], ["14"])  # seven fields, no padding, no ordered copy
        self.bg("run", "--cores", "3", "--", "sleep", "1", env=env)   # 14 + 3 > 16 although the profile says 1
        self.wait_for(lambda: self.ev("queued", "sleep 1"))
        time.sleep(1.5)
        self.assertEqual(self.ev("start", "sleep 1"), [])
        self.bg("run", "--cores", "2", "--", "sleep", "2", env=env)   # 14 + 2 = 16 fits
        s = self.wait_for(lambda: self.ev("start", "sleep 2"))[0]
        self.assertNotIn("est", s)
        self.assertEqual(self.ev("wait_load"), [])
        self.assertEqual(self.ev("adapt_would"), [])
        self.assertEqual(self.status()["machine"]["cores_used"], 16)

    def test_off_end_event_has_no_accounting(self):
        self.write_config(adaptive="off")
        self.assertEqual(self.cl("run", "--cores", "2", "--", "true").returncode, 0)
        e = self.ev("end")[0]
        for k in ("acc_max", "acc_avg", "est", "est_src"):
            self.assertNotIn(k, e)


class LiveAccounting(AdaptBase):
    def cfg16(self, **kv):
        self.write_config(**kv)
        return self.cfg()

    def test_rises_with_load_and_falls_after_the_window(self):
        cfg = self.cfg16(adapt_warmup=45, adapt_window=60)
        a = adapt.Account(cfg, 2, False, 0)
        self.assertEqual(a.update(10, 0.2), 2)     # warm-up: the estimate holds although the job is idle
        self.assertEqual(a.update(20, 5.1), 4)     # ... and a job that already uses more is counted by use (mean 2.65)
        self.assertEqual(a.update(50, 0.1), 3)     # after warm-up the window mean counts (0.2, 5.1, 0.1)
        self.assertEqual(a.update(79, 0.1), 3)     # the 5.1 sample is still inside the window
        self.assertEqual(a.update(81, 0.1), 1)     # 60 s later it is gone
        self.assertEqual(a.update(82, 400.0), 16)  # never above the pool
        self.assertEqual(a.max, 16)

    def test_warmup_lasts_45_seconds_by_default(self):
        self.assertEqual(self.cfg()["adapt_warmup"], 300)  # (this test class overrides it) ...
        cfg = Config(os.devnull)
        cfg.v["pool"] = 16  # the default pool depends on the machine's cpu count
        self.assertEqual((cfg["adapt_warmup"], cfg["adapt_window"], cfg["overcommit"]), (45, 60, 2))
        a = adapt.Account(cfg, 4, False, 0)
        self.assertEqual(a.update(44, 0.5), 4)
        self.assertEqual(a.update(46, 0.5), 1)

    def test_pinned_never_goes_below_its_value(self):
        a = adapt.Account(self.cfg16(adapt_warmup=0), 3, True, 0)
        for t in range(0, 300, 5):
            self.assertGreaterEqual(a.update(t, 0.1), 3)
        for t in range(301, 365, 5):
            acc = a.update(t, 5.0)
        self.assertEqual(acc, 6)  # but a pinned job that really uses more is counted by use (mean 5 + 0.5)

    def test_acc_event_at_most_once_per_30_seconds(self):
        self.cfg16()
        rec = os.path.join(self.dir, "now", "heavy-1-1")
        os.makedirs(os.path.dirname(rec), exist_ok=True)
        self.put(rec, "1\t0\td\t-\tL\tcmd\t01\t06\n")
        cfg = Config(os.path.join(self.tmp, "config.ini"))
        a = adapt.Account(cfg, 1, False, 0)
        clock, events = [1000.0], []
        fake_time = types.SimpleNamespace(time=lambda: clock[0])
        with mock.patch.object(runner, "time", fake_time):
            for i in range(40):  # every 2 s the load climbs by one core: 80 s
                clock[0] = 1000.0 + 2 * i
                runner._account(a, rec, "on", 1.5 + i * 0.5, lambda name, **kw: events.append((clock[0], name, kw)))
        self.assertTrue(all(e[1] == "acc" for e in events))
        self.assertGreaterEqual(len(events), 2)
        times = [e[0] for e in events]
        self.assertTrue(all(b - a_ >= 30 for a_, b in zip(times, times[1:])), times)
        self.assertLessEqual(len(events), 3)  # 80 s: at most one per 30 s window
        self.assertTrue({"from", "to", "live"} <= set(events[0][2]))
        self.assertEqual(events[0][2]["from"], 1)
        # the record follows the accounted value
        self.assertEqual(self.read(rec).split("\t")[6], "%02d" % a.acc)

    def test_in_a_real_run_record_end_event_and_acc_event(self):
        self.write_config(adapt_warmup=1, adapt_window=1, adapt_min_run_s=1)
        t0, seen = [None], []
        rec_glob = os.path.join(self.dir, "now", "heavy-*")

        def usage(pids):
            if t0[0] is None:
                t0[0] = time.time()
            seen.append(int(self.read(glob.glob(rec_glob)[0]).split("\t")[6]))  # accounted before this sample
            return (400.0 if time.time() - t0[0] < 3 else 50.0), 1               # 4 cores, then 0.5

        with mock.patch.object(procs, "usage", usage):
            os.environ.pop("CORELOCKS_JOB", None)
            os.environ.pop("SLOT_ID", None)
            rc = runner.run(self.cfg(), pool.State(self.dir), "heavy", 2, ["sleep", "9"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen[0], 2)            # started by the order
        self.assertIn(5, seen)                  # ceil(4 + 0.3) while it ran hot
        self.assertEqual(seen[-1], 1)           # ceil(0.5 + 0.3) after the window moved on
        e = self.ev("end")[0]
        self.assertEqual((e["acc_max"], e["est"], e["est_src"]), (5, 2, "order"))
        self.assertTrue(1 < e["acc_avg"] < 5, e["acc_avg"])
        acc = self.ev("acc")
        self.assertEqual(len(acc), 1)           # the fall came inside the 30 s of the first event
        self.assertEqual((acc[0]["from"], acc[0]["to"]), (2, 5))
        self.assertEqual(self.ev("start")[0]["est"], 2)


class ProfilesFile(AdaptBase):
    def journal_runs(self, n=3, cmd="bash tools/a.sh", used=2.0):
        for _ in range(n):
            journal.write(self.dir, self.cfg(), "end", id="1", kind="heavy", cores=6, cwd="a/b", cmd=cmd, rc=0,
                          run_s=60, wait_s=0, cpu_used=used, acc_avg=used)

    def test_broken_or_empty_file_is_rebuilt_from_journal(self):
        self.journal_runs(4)
        path = os.path.join(self.dir, "profiles.json")
        for junk in ("", "{broken", "[1, 2]", '{"k": 5}', '{"k": {"runs": "x"}}', "null"):
            self.put(path, junk)
            d = adapt.load(self.cfg(), self.dir)
            self.assertEqual(d["tools/a.sh"]["runs"], [2.0] * 4, junk)
            self.assertEqual(json.loads(self.read(path))["tools/a.sh"]["runs"], [2.0] * 4, junk)  # healed on disk
        self.put(path, "{broken")
        out = self.cl("profiles", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)[0]["estimate"], 2)

    def test_broken_file_does_not_break_a_run(self):
        self.put(os.path.join(self.dir, "profiles.json"), "\x00\x00 not json")
        self.assertEqual(self.cl("run", "--cores", "2", "--", "true").returncode, 0)
        s = self.ev("start")[0]
        self.assertEqual((s["est"], s["est_src"]), (2, "order"))

    def test_rebuild_option(self):
        self.journal_runs(5)
        self.put(os.path.join(self.dir, "profiles.json"), json.dumps({"stale": {"runs": [9.0] * 5, "updated": 1}}))
        out = self.cl("profiles", "--rebuild", "--json")
        keys = [r["key"] for r in json.loads(out.stdout)]
        self.assertEqual(keys, ["tools/a.sh"])

    def test_concurrent_updates_lose_nothing(self):
        self.write_config(adapt_runs=100)
        script = ("import sys; sys.path.insert(0, %r)\nfrom corelocks import adapt\nfrom corelocks.config import Config\n"
                  "cfg = Config(%r)\nfor i in range(8):\n    adapt.record(cfg, %r, 'shared', float(sys.argv[1]), 60, 0)\n"
                  "    adapt.record(cfg, %r, 'own' + sys.argv[1], 1.0, 60, 0)\n"
                  % (ROOT, os.path.join(self.tmp, "config.ini"), self.dir, self.dir))
        adapt._save(self.dir, {})
        procs_ = [subprocess.Popen([sys.executable, "-c", script, str(i + 1)], env=self.env()) for i in range(6)]
        stop, bad = threading.Event(), []

        def reader():
            while not stop.is_set():
                if adapt._read(self.dir) is None:  # an atomic replace never exposes a half-written file
                    bad.append(open(os.path.join(self.dir, "profiles.json")).read()[:80])
                    return

        th = threading.Thread(target=reader)
        th.start()
        for p in procs_:
            self.assertEqual(p.wait(60), 0)
        stop.set()
        th.join(10)
        self.assertEqual(bad, [])
        d = json.loads(self.read(os.path.join(self.dir, "profiles.json")))
        self.assertEqual(sorted(d["shared"]["runs"]), sorted(float(i + 1) for i in range(6) for _ in range(8)))
        for i in range(6):
            self.assertEqual(d["own%d" % (i + 1)]["runs"], [1.0] * 8)
        self.assertEqual([n for n in os.listdir(self.dir) if ".tmp" in n], [])

    def test_jobs_finishing_together_all_get_recorded(self):
        self.write_config(adapt_min_run_s=1, adaptive="observe")
        ps = [self.bg("run", "--cores", "1", "--", "sleep", "2") for _ in range(6)]
        for p in ps:
            self.assertEqual(p.wait(30), 0)
        d = json.loads(self.read(os.path.join(self.dir, "profiles.json")))
        self.assertEqual(len(d["sleep 2"]["runs"]), 6)


@unittest.skipUnless(os.path.exists(os.path.join(ROOT, "slots.sh")), "no bash scheme here")
class LegacyBash(AdaptBase):
    """slots.sh / run.sh / status-legacy.sh stay for rollback and test.sh: they must live with new-format records."""

    def legacy_dir(self, record):
        d = os.path.join(self.tmp, "legacy")
        os.makedirs(os.path.join(d, "now"))
        os.makedirs(os.path.join(d, "wait"))
        sl = subprocess.Popen(["sleep", "60"])
        self.procs.append(sl)
        self.put(os.path.join(d, "now", "heavy-%d-1" % sl.pid), record % dict(pid=sl.pid, now=int(time.time())))
        return d

    def bash(self, d, *args):
        env = self.env(LOCKS_DIR=d)
        r = subprocess.run(["bash"] + list(args), env=env, cwd=d, timeout=30,  # bash cuts UTF-8 text mid-character
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        r.stdout, r.stderr = (x.decode("utf-8", "replace") for x in (r.stdout, r.stderr))
        return r

    REC = "%(pid)d\t%(now)d\td\t-\tL\tcmd\t08\t06\n"  # accounted 8, ordered 6

    def test_no_octal_error_on_zero_padded_field(self):
        d = self.legacy_dir(self.REC)
        r = self.bash(d, os.path.join(ROOT, "slots.sh"), "--take", "16", "1", "99999", "1", "d", "c")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        r = self.bash(d, os.path.join(ROOT, "status-legacy.sh"))
        self.assertNotIn("value too great", r.stderr)
        self.assertNotIn("value too great", r.stdout)

    def test_slots_take_counts_the_accounted_value(self):
        # BUG: slots.sh reads `read -r pid _ _ _ _ _ c`, so with the new field 8 the variable c gets "08<TAB>06", is not a
        # number and falls back to 2. The plan says "bash readers see field 7 as a number" - they do not: the record
        # counts as 2 cores instead of 8, so after a rollback to bash the pool looks emptier than it is.
        d = self.legacy_dir(self.REC)
        r = self.bash(d, os.path.join(ROOT, "slots.sh"), "--take", "10", "3", "99999", "1", "d", "c")
        self.assertEqual(r.returncode, 1, "8 accounted + 3 > 10 must be refused; got %r" % r.stderr)

    def test_status_legacy_shows_the_accounted_value(self):
        # BUG: same cause as above: status-legacy.sh shows the job as "heavy x2" instead of "heavy x8".
        d = self.legacy_dir(self.REC)
        r = self.bash(d, os.path.join(ROOT, "status-legacy.sh"))
        self.assertIn("×8 ", r.stdout)

    def test_seven_field_record_with_leading_zero(self):
        # BUG (latent): a 7-field record with a padded field 7 makes slots.sh fail with "value too great for base" (bash
        # reads 08 as octal). The new code never writes such a record (field 8 always follows, which hides the problem
        # by making `c` a non-number), so this only bites if the layout ever changes; slots.sh should strip zeros.
        d = self.legacy_dir("%(pid)d\t%(now)d\td\t-\tL\tcmd\t08\n")
        r = self.bash(d, os.path.join(ROOT, "slots.sh"), "--take", "16", "1", "99999", "1", "d", "c")
        self.assertNotIn("value too great", r.stderr)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
