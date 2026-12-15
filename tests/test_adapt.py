"""Adaptive cores (profiles, admission by estimate, live accounting, record format)."""
import json
import os
import unittest
from unittest import mock

from corelocks import adapt, board, journal, pool, procs
from corelocks.config import Config
from tests.base import Base


class Key(unittest.TestCase):
    def test_keys(self):
        k = adapt.cmd_key
        self.assertEqual(k("bash tools/verify_all.sh"), "tools/verify_all.sh")
        self.assertEqual(k("tools/shots.sh suite:countries check --full"),
                         "tools/shots.sh suite:countries check --full")
        self.assertEqual(k("-I /w/worktrees/wt-a/tools/sweep/ios_sweep.py"), "tools/sweep/ios_sweep.py")
        self.assertEqual(k(["python3", "-u", "/a/tools/x.py", "--b", "--a=1", "one", "two", "three"]),
                         "tools/x.py one two --a --b")
        self.assertEqual(k("tools/x.sh"), k("/other/wt/tools/x.sh"))
        self.assertEqual(k("env JOBS=6 SEEDS=1 2 3 bash tools/bench.sh"), "tools/bench.sh")
        self.assertEqual(k("bash -c cd game-a; MINUTES=1 SEEDS='1 2 3' JOBS=6 bash tools/rate_check.sh $TMPDIR/p/t16"),
                         "tools/rate_check.sh")
        self.assertEqual(k("env TMPDIR=/private/tmp/x BOT=0 bash tools/verify_all.sh", ("BOT", "TMPDIR")),
                         "tools/verify_all.sh BOT=0")  # a path value never enters a key
        self.assertEqual(k("env TMPDIR=/private/tmp/x BOT=0 bash tools/verify_all.sh"), "tools/verify_all.sh")  # not listed: ignored
        self.assertEqual(k("python3 tools/sweep/android_sweep.py Pixel_9a 5554"),
                         "tools/sweep/android_sweep.py Pixel_9a")
        self.assertEqual(k("python3 tools/sweep/ios_sweep.py 0A1B2C3D-4E5F-6071-8293-A4B5C6D7E8F9 iPhone"),
                         "tools/sweep/ios_sweep.py iPhone")
        self.assertNotEqual(k("tools/x.sh --full"), k("tools/x.sh"))

    def test_skip_core_once_does_not_split(self):
        k = adapt.cmd_key
        self.assertEqual(k("env SKIP_ONCE=1 bash tools/run_tests.sh game-a"),
                         k("bash tools/run_tests.sh game-a"))
        self.assertEqual(k("env BOT=0 SKIP_ONCE=1 bash tools/verify_all.sh", ("BOT",)), "tools/verify_all.sh BOT=0")

    def test_long_seed_lists(self):
        cfg = dict(log_cmd=True)
        seeds = " ".join(map(str, range(1, 49)))
        a = ["env", "CHAPTERS=5", "PROFILES=half", "SEEDS=" + seeds, " STRATEGY=collector", "JOBS=6",
             "bash", "tools/bench.sh"]
        t = journal.cmd_text(a, cfg)
        self.assertIn("bash tools/bench.sh", t)
        self.assertEqual(adapt.cmd_key(t, ("STRATEGY",)), "tools/bench.sh STRATEGY=collector")
        b = ["bash", "-c", "cd game-a; MINUTES=1 SEEDS='%s  %s' JOBS=6 bash tools/rate_check.sh $TMPDIR/x"
             % (seeds, " ".join(map(str, range(101, 149))))]
        t = journal.cmd_text(b, cfg)
        self.assertEqual(adapt.cmd_key(t), "tools/rate_check.sh")
        self.assertLessEqual(len(t), 200)

    def test_short_numbers_untouched_and_masked(self):
        cfg = dict(log_cmd=True)
        self.assertEqual(journal.cmd_text(["x.sh", "1", "2", "3"], cfg), "x.sh 1 2 3")
        self.assertEqual(journal.cmd_text(["x.sh", "1", "2", "3", "4"], cfg), "x.sh 1…4")
        t = journal.cmd_text(["API_KEY=abc", "x.sh", "1", "2", "3", "4", "5"], cfg)
        self.assertEqual(t, "API_KEY=*** x.sh 1…5")


class JournalKey(Base):
    """The key is computed once from the whole masked command and recorded in the journal."""
    pool = 16

    def cfg(self, **kv):
        self.write_config(**kv)
        return Config(os.path.join(self.tmp, "config.ini"))

    def test_long_command_gets_the_right_key_and_events_agree(self):
        pad = ["padding%d" % i for i in range(40)]   # the script sits beyond the 200-character cut
        for name in ("tools/a.py", "tools/b.py"):
            self.assertEqual(self.cl("run", "--cores", "1", "--", "true", *pad, name).returncode, 0)
        evs = [e for e in self.events() if e["ev"] in ("start", "end")]
        self.assertEqual(len(evs), 4)
        self.assertEqual(evs[0]["cmd"], evs[2]["cmd"])            # the cut text cannot tell them apart
        self.assertLessEqual(len(evs[0]["cmd"]), 200)
        self.assertEqual([e["key"] for e in evs], ["tools/a.py"] * 2 + ["tools/b.py"] * 2)
        self.assertTrue(all(e["key"] for e in self.events()))     # queued etc. carry it too

    def test_secrets_never_enter_the_key(self):
        cfg = {"log_cmd": True, "adapt_env": "API_TOKEN, MY_KEY, BOT"}
        argv = ["env", "API_TOKEN=abc", "MY_KEY=ok", "BOT=0", "tools/x.sh", "--password", "hunter2", "--token=zzz",
                "https://user:pw@host", "Bearer", "tok9"]
        key = adapt.cmd_key(journal.cmd_text(argv, cfg, cut=False), adapt.env_names(cfg))
        self.assertEqual(key, "tools/x.sh BOT=0 Bearer --password --token")
        self.assertEqual(adapt.cmd_key("env MY_KEY=ok tools/x.sh", ("MY_KEY",)), "tools/x.sh")   # unmasked text too
        for secret in ("abc", "hunter2", "zzz", "pw", "tok9", "API_TOKEN", "MY_KEY"):
            self.assertNotIn(secret, key)

    def test_log_cmd_false_reveals_only_the_program(self):
        self.cfg(log_cmd="false")
        script = os.path.join(self.tmp, "x.sh")
        self.put(script, "#!/bin/sh\nexit 0\n")
        os.chmod(script, 0o755)
        self.assertEqual(self.cl("run", "--cores", "1", "--", script, "--token", "hunter2", "tools/y.sh").returncode, 0)
        for e in self.events():
            self.assertEqual((e["cmd"], e["key"]), ("x.sh", "x.sh"))
        self.assertNotIn("hunter2", json.dumps(self.events()))

    def test_start_source_parent_reaches_the_journal(self):
        self.cfg(adaptive="on", load_gate="false", adapt_env="BOT")
        os.makedirs(self.dir, exist_ok=True)
        cfg = Config(os.path.join(self.tmp, "config.ini"))
        for _ in range(3):
            adapt.record(cfg, self.dir, "tools/a.py", 2.0, 60, 0)
        self.assertEqual(self.cl("run", "--cores", "5", "--", "env", "BOT=1", "true", "tools/a.py").returncode, 0)
        s = self.ev("start")[0]
        self.assertEqual((s["key"], s["est"], s["est_src"]), ("tools/a.py BOT=1", 2, "profile:parent"))
        self.assertEqual(self.ev("end")[0]["est_src"], "profile:parent")

    def test_parent_levels(self):
        cfg = self.cfg()
        os.makedirs(self.dir)
        for _ in range(3):
            adapt.record(cfg, self.dir, "tools/a.sh", 3.0, 60, 0)
        est = lambda k: adapt.estimate(cfg, self.dir, k, 9)
        self.assertEqual(est("tools/a.sh"), (3, "profile"))
        self.assertEqual(est("tools/a.sh BOT=1"), (3, "profile:parent"))          # a new env variable: the parent's
        self.assertEqual(est("tools/a.sh one --full"), (3, "profile:parent"))     # script only
        self.assertEqual(est("tools/other.sh BOT=1"), (9, "order"))
        for _ in range(3):
            adapt.record(cfg, self.dir, "tools/a.sh BOT=1", 1.0, 60, 0)
        self.assertEqual(est("tools/a.sh BOT=1"), (1, "profile"))                 # enough runs of its own
        adapt.record(cfg, self.dir, "tools/c.sh X=1", 4.0, 60, 0)
        adapt.record(cfg, self.dir, "tools/c.sh Y=1", 4.0, 60, 0)
        adapt.record(cfg, self.dir, "tools/c.sh", 4.0, 60, 0)
        self.assertEqual(est("tools/c.sh Z=1"), (4, "profile:parent"))            # runs of the siblings are pooled
        for v in ("BOT=0", "BOT=1"):                                              # a key without env: its env variants
            adapt.record(cfg, self.dir, "tools/d.sh " + v, 2.0, 60, 0)
        adapt.record(cfg, self.dir, "tools/d.sh BOT=2", 2.0, 60, 0)
        self.assertEqual(est("tools/d.sh"), (2, "profile:parent"))

    def test_general_program_has_no_script_level(self):
        cfg = self.cfg()
        os.makedirs(self.dir)
        for _ in range(3):
            adapt.record(cfg, self.dir, "cargo fmt", 1.0, 60, 0)
        self.assertEqual(adapt.estimate(cfg, self.dir, "cargo build --release", 4), (4, "order"))
        for _ in range(3):
            adapt.record(cfg, self.dir, "cargo build BOT=1", 3.0, 60, 0)
        self.assertEqual(adapt.estimate(cfg, self.dir, "cargo build", 4), (3, "profile:parent"))   # env variants still pool

    def test_old_and_new_events_mixed(self):
        cfg = self.cfg(adapt_env="BOT")
        os.makedirs(self.dir, exist_ok=True)
        w = lambda **kw: journal.write(self.dir, cfg, "end", id="1", kind="heavy", cores=2, cwd="a/b", rc=0, run_s=60,
                                       wait_s=0, cpu_used=1.0, acc_avg=2.0, **kw)
        for _ in range(3):
            w(cmd="env BOT=0 bash tools/old.sh")                       # old event: parsed from the text
        for _ in range(3):
            w(cmd="head of a long command", key="tools/new.sh")        # new event: the recorded key
        prof = adapt.rebuild(cfg, self.dir)
        self.assertEqual(sorted(prof), ["tools/new.sh", "tools/old.sh BOT=0"])
        board._cache.clear()
        rows = board.all_rows(self.dir)
        self.assertEqual(sorted(board.cmd_key(r[7], r[11]) for r in rows),
                         ["tools/new.sh"] * 3 + ["tools/old.sh"] * 3)   # the board has no adapt_env: BOT is not in its fallback
        q = board.runs(self.dir, {"cmd": "tools/new.sh"})
        self.assertEqual(q["total"], 3)

    def test_live_rows_take_the_key_from_the_journal(self):
        self.write_config(pool=1, adapt_env="BOT")
        with mock.patch.object(board, "_jsonl", wraps=board._jsonl) as rd:
            board._cache.clear()
            self.assertEqual(board._state(Config(os.path.join(self.tmp, "config.ini")), self.dir)["running"], [])
            rd.assert_not_called()   # nothing live: the journal is not read at all
        for _ in range(2):   # one holds the only core, the other waits
            self.bg("run", "--cores", "1", "--", "env", "BOT=1", "sleep", "30")
        self.wait_for(lambda: self.ev("start") and self.ev("queued") and len(self.ev("queued")) == 2)
        board._ENV = ()   # the board's own text parse would say "sleep 30"
        s = self.wait_for(lambda: (lambda st: st if st["running"] and st["waiting"] else None)(
            (board._cache.clear(), board._state(Config(os.path.join(self.tmp, "config.ini")), self.dir))[1]))
        self.assertEqual(s["running"][0]["key"], "sleep BOT=1 30")
        self.assertEqual(s["waiting"][0]["key"], "sleep BOT=1 30")

    def test_key_is_capped(self):
        k = adapt.cmd_key("tools/x.sh " + " ".join("--flag%d" % i for i in range(200)))
        self.assertLessEqual(len(k), 200)
        self.assertTrue(k.startswith("tools/x.sh --flag"))
        self.assertLessEqual(len(adapt.cmd_key("tools/x.sh " + "a" * 5000)), 200)


class Profiles(Base):
    pool = 16

    def cfg(self, **kv):
        self.write_config(**kv)
        return Config(os.path.join(self.tmp, "config.ini"))

    def end(self, cmd, used, rc=0, run_s=60, **kw):
        os.makedirs(self.dir, exist_ok=True)
        journal.write(self.dir, self.cfg(), "end", id="1", kind="heavy", cores=6, cwd="a/b", cmd=cmd, rc=rc,
                      run_s=run_s, wait_s=0, cpu_used=used, **kw)

    def test_rebuild_and_estimate(self):
        cfg = self.cfg()
        for u in (2.0, 1.9, 2.1, 2.0, 1.8):
            self.end("bash tools/a.sh", u, acc_avg=u)
        self.end("bash tools/a.sh", 5, rc=1)       # failed: ignored
        self.end("bash tools/a.sh", 5, run_s=3)    # too short: ignored
        self.end("bash tools/b.sh", 2.0)   # no accounting: never seeds a profile
        self.assertEqual(adapt.estimate(cfg, self.dir, "tools/b.sh", 6), (6, "order"))
        self.assertEqual(adapt.estimate(cfg, self.dir, "tools/a.sh", 6), (2, "profile"))  # 1.9 -> ceil(1.7-...)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "profiles.json")))
        self.assertEqual(adapt.estimate(cfg, self.dir, "tools/none.sh", 6), (6, "order"))

    def test_growth_outlier_and_acc_avg(self):
        cfg = self.cfg()
        os.makedirs(self.dir)
        for _ in range(7):
            adapt.record(cfg, self.dir, "k", 2.0, 60, 0)
        adapt.record(cfg, self.dir, "k", 9.0, 60, 0)   # one outlier does not move it
        self.assertEqual(adapt.estimate(cfg, self.dir, "k", 6)[0], 2)
        for _ in range(3):
            adapt.record(cfg, self.dir, "k", 5.0, 60, 0)
        self.assertEqual(adapt.estimate(cfg, self.dir, "k", 1), (5, "profile"))
        self.end("tools/z.sh", 1.0, acc_avg=3.0)  # the accounted average wins over cpu_used
        self.end("tools/z.sh", 1.0, acc_avg=3.0, use_avg=2.1)  # newer runs: the live average without the reserve
        self.end("tools/z.sh", 2.5, acc_avg=3.0, use_avg=2.1)  # never below the rusage average
        self.end("tools/z.sh", 1.0, acc_avg=3.0, use_avg=None)  # ended before the first sample
        self.assertEqual(adapt.rebuild(cfg, self.dir)["tools/z.sh"]["runs"], [3.0, 2.1, 2.5, 3.0])

    def test_estimate_does_not_add_the_reserve_twice(self):
        cfg = self.cfg()
        os.makedirs(self.dir)
        est = 6
        for _ in range(8):   # a command that always uses 2 cores, run after run
            a = adapt.Account(cfg, est, False, 0)
            for t in range(2, 122, 2):
                a.update(t, 2.0)
            self.assertEqual(a.acc, 3)   # running: ceil(2 + 0.5)
            adapt.record(cfg, self.dir, "k", adapt._used(dict(acc_avg=a.avg(122), use_avg=a.use(), cpu_used=1.9)), 122, 0)
            est = adapt.estimate(cfg, self.dir, "k", 6)[0]
        self.assertEqual(est, 2)

    def test_pinned_and_broken_file(self):
        self.cores = {"*bench.sh*": "6!"}
        cfg = self.cfg()
        self.assertEqual(adapt.estimate(cfg, self.dir, "tools/bench.sh", 3, ["tools/bench.sh"]), (6, "pinned"))
        os.makedirs(self.dir, exist_ok=True)
        self.put(os.path.join(self.dir, "profiles.json"), "{broken")
        self.assertEqual(adapt.load(cfg, self.dir), {})


class Robust(Base):
    def test_broken_profile_and_journal_never_stop_a_command(self):
        self.write_config(adaptive="on")
        os.makedirs(self.dir)
        self.put(os.path.join(self.dir, "profiles.json"), json.dumps({"sleep 0": {"runs": [None, None, None]}}))
        r = self.cl("run", "--cores", "1", "--", "true")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(self.ev("end")), 1)
        os.unlink(os.path.join(self.dir, "profiles.json"))   # rebuild from a journal with a broken line
        with open(os.path.join(self.dir, "events.jsonl"), "a") as fh:
            fh.write("garbage\n")
        self.assertEqual(adapt.load(Config(os.path.join(self.tmp, "config.ini")), self.dir), {})


class Accounting(Base):
    def test_account_rises_and_falls_by_window(self):
        cfg = Config(os.path.join(self.tmp, "config.ini"))
        a = adapt.Account(cfg, 1, False, 0)
        self.assertEqual(a.update(2, 3.2), 4)       # warm-up: max(est, ceil(live + headroom))
        self.assertEqual(a.update(50, 0.5), 3)      # after warm-up the mean of the window (3.2, 0.5) counts
        self.assertEqual(a.update(130, 0.5), 1)     # ... and 60 s later it is gone
        p = adapt.Account(cfg, 3, True, 0)
        self.assertEqual(p.update(100, 0.1), 3)     # pinned never goes below its value

    def test_burst_does_not_count_but_sustained_load_does(self):
        self.write_config(pool=16)
        cfg = Config(os.path.join(self.tmp, "config.ini"))
        a = adapt.Account(cfg, 1, False, 0)
        for t in range(0, 120, 2):                   # 1 core, with one 12-core sample (a burst of a few seconds)
            acc = a.update(t, 12.0 if t == 70 else 1.0)
            if t >= 50:                              # after warm-up
                self.assertLessEqual(acc, 2, t)
        for t in range(120, 240, 2):                 # sustained 5 cores: ceil(5 + 0.5) = 6 once the window is full
            acc = a.update(t, 5.0)
        self.assertEqual(acc, 6)
        for t in range(240, 310, 2):                 # idle: falls back after the window passes
            acc = a.update(t, 0.2)
        self.assertEqual(acc, 1)

    def test_record_keeps_length_and_old_records_read(self):
        os.makedirs(os.path.join(self.dir, "now"))
        path = os.path.join(self.dir, "now", "heavy-1-1")
        self.put(path, "1\t0\td\t-\tL\tcmd\t04\t06\n")
        n = os.path.getsize(path)
        pool.set_acc(path, 9, "on")
        self.assertEqual(os.path.getsize(path), n)
        self.assertEqual(self.read(path).split("\t")[6:8], ["09", "06\n"])
        f = pool._rec_fields("heavy-1-1", False, "1\t0\td\t-\tL\tcmd\t3".split("\t"))[1]
        self.assertEqual((f["ordered"], f["observed"]), (3, None))


class Admission(Base):
    pool = 16

    def setUp(self):
        super().setUp()
        self.write_config(adaptive="on", load_gate="false")

    def hold(self, cores, est_profile=None):
        return self.bg("heavy", "--cores", str(cores), "sleep", "30")

    def test_profile_lets_small_job_in_beside_big_orders(self):
        # 14 of 16 ordered, the job asks 3 but its profile says 1: 14 + 1 <= 16 starts at once
        self.write_config(cores_max=14)
        self.bg("run", "--cores", "14", "--", "sleep", "30")
        self.wait_for(lambda: self.ev("start"))
        os.makedirs(self.dir, exist_ok=True)
        for _ in range(3):
            adapt.record(Config(os.path.join(self.tmp, "config.ini")), self.dir, "sleep 1", 1.0, 60, 0)
        self.bg("run", "--cores", "3", "--", "sleep", "1")
        self.wait_for(lambda: len(self.ev("start")) == 2)
        s = self.ev("start")[-1]
        self.assertEqual((s["est"], s["est_src"], s["used_at_start"]), (1, "profile", 14))

    def test_full_waits_and_load_gate(self):
        for _ in range(3):
            self.bg("run", "--cores", "6", "--", "sleep", "30")
        self.wait_for(lambda: len(self.ev("start")) == 3)   # 18 = pool 16 + overcommit 2
        self.bg("run", "--cores", "1", "--", "sleep", "30")
        self.wait_for(lambda: len(self.ev("queued")) == 4)
        self.assertEqual(len(self.ev("start")), 3)

    def test_load_gate(self):
        self.write_config(load_gate="true")
        self.put(os.path.join(self.tmp, "busy"), "30")
        e = self.env(CORELOCKS_BUSY_FILE=os.path.join(self.tmp, "busy"))
        self.bg("run", "--cores", "1", "--", "sleep", "30", env=e)
        self.wait_for(lambda: self.ev("wait_load"))
        self.put(os.path.join(self.tmp, "busy"), "0")
        self.assertEqual(self.wait_for(lambda: self.ev("start"))[0]["why"], ["load"])

    def test_start_says_why_it_waited(self):
        self.write_config(adaptive="on", load_gate="false", pool=2, overcommit=0)
        self.bg("run", "--cores", "2", "--", "sleep", "3")
        self.wait_for(lambda: self.ev("start"))
        self.assertEqual(self.cl("run", "--cores", "2", "--", "true").returncode, 0)
        first, second = self.ev("start")
        self.assertNotIn("why", first)
        self.assertEqual(second["why"], ["busy"])

    def test_end_has_accounting_and_record_has_both_fields(self):
        self.bg("run", "--cores", "3", "--", "sleep", "5")
        rec = os.path.join(self.dir, "now")
        f = self.wait_for(lambda: os.path.isdir(rec) and [n for n in os.listdir(rec) if not n.startswith(".")])[0]
        t = self.wait_for(lambda: len(self.read(os.path.join(rec, f)).split("\t")) >= 8 and self.read(os.path.join(rec, f)))
        self.assertEqual(t.split("\t")[6:8], ["03", "03\n"])
        e = self.wait_for(lambda: self.ev("end"))[0]
        self.assertEqual((e["est"], e["est_src"], e["acc_max"]), (3, "order", 3))
        self.assertTrue(e["acc_avg"] >= 1)

    def test_observe_logs_would(self):
        self.write_config(adaptive="observe", pool=2)
        self.bg("run", "--cores", "2", "--", "sleep", "30")
        self.wait_for(lambda: self.ev("start"))
        for _ in range(3):
            adapt.record(Config(os.path.join(self.tmp, "config.ini")), self.dir, "sleep 1", 1.0, 60, 0)
        self.bg("run", "--cores", "2", "--", "sleep", "1")
        self.wait_for(lambda: self.ev("adapt_would"))
        self.assertEqual(len(self.ev("start")), 1)


if __name__ == "__main__":
    unittest.main()
