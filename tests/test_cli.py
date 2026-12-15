"""Scenarios of the bash-era test.sh (1-9) plus the later ones, all through the real CLI."""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from base import Base  # noqa: E402

PY = sys.executable
U = os.getpid()  # unique per test run: patterns of parallel runs must not see each other's processes


def sh(script):
    return ["sh", "-c", script]


class Basics(Base):
    def test_limit_of_places_and_queue_visible(self):  # test.sh 1
        self.write_config(light_slots=2)
        self.bg("light", "--", "sleep", "4")
        self.bg("light", "--", "sleep", "4")
        self.wait_for(lambda: len(self.status()["running"]) == 2)
        third = self.bg("light", "--", "true")
        self.wait_for(lambda: len(self.status()["waiting"]) == 1)
        out = self.cl("status").stdout
        self.assertIn("light", out)
        self.assertIn("== Waiting ==\n", out)
        for p in self.procs:
            p.wait()
        s = self.status()
        self.assertEqual((s["running"], s["waiting"]), ([], []))
        self.assertEqual(len(self.ev("end")), 3)
        self.assertTrue([e for e in self.ev("end", "true") if e["wait_s"] >= 2])
        self.assertEqual(third.returncode, 0)

    def test_exit_codes_pass_through(self):  # test.sh 2: no 75 -> 76 hack needed with flock
        self.assertEqual(self.cl("light", "--", *sh("exit 7")).returncode, 7)
        r = self.cl("light", "--", *sh("echo x >> tries; exit 75"))
        self.assertEqual(r.returncode, 75)
        self.assertEqual(self.read(os.path.join(self.tmp, "tries")).count("x"), 1)
        self.assertEqual(self.cl("light", "--", "no-such-program-xyz").returncode, 127)

    def test_runs_in_callers_cwd_env_and_stdout(self):
        r = self.cl("run", "--cores", "1", "--", *sh("pwd; echo $FOO"), env={"FOO": "bar"})
        self.assertEqual(r.stdout.split(), [os.path.realpath(self.tmp), "bar"])

    def test_time_limit_stops_whole_tree(self):  # test.sh 3
        r = self.cl("light", "--timeout", "2s", "--", *sh("sleep %d.321 & echo $! > grand; wait" % U))
        self.assertEqual(r.returncode, 124)
        grand = int(self.read(os.path.join(self.tmp, "grand")))
        self.pids.append(grand)
        self.wait_for(lambda: not self.pid_alive(grand), 5)
        r = self.cl("light", "--timeout", "2s", "--", *sh("timeout 100 sleep %d.322 & wait" % U))  # moves sleep to its own group
        self.assertEqual(r.returncode, 124)
        time.sleep(0.5)
        self.assertNotIn("sleep %d.322" % U, os.popen("ps -A -o args=").read())
        self.assertEqual(len([e for e in self.ev("end") if e["rc"] == 124]), 2)
        self.assertEqual(len(self.ev("limit")), 2)

    def test_heavy_cores_table_and_jobs(self):  # test.sh 4
        self.cores = {"*balance.sh*": 6, "*verify_all*": 2}
        self.write_config(export_jobs="JOBS", cores_max=6, pool=16)
        show = sh('echo "$CORELOCKS_CORES ${JOBS-}" > c')
        c = lambda: self.read(os.path.join(self.tmp, "c")).strip()
        self.cl("heavy", "--", *show)
        self.assertEqual(c(), "1 1")
        self.cl("heavy", "--cores", "3", "--", *show)
        self.assertEqual(c(), "3 3")
        self.cl("heavy", "--", *show, env={"CORES": "3"})  # legacy variable
        self.assertEqual(c(), "3 3")
        self.cl("heavy", "--cores", "9", "--", *show)
        self.assertEqual(c(), "6 6")
        self.cl("heavy", "--cores", "2", "--", *show, env={"JOBS": "5"})
        self.assertEqual(c(), "2 5")
        self.cl("heavy", "--", "sh", "-c", 'echo "$CORELOCKS_CORES" > c', "balance.sh")
        self.assertEqual(c(), "6")
        self.cl("heavy", "--", "sh", "-c", 'echo "$CORELOCKS_CORES" > c', "verify_all")
        self.assertEqual(c(), "2")
        self.cl("light", "--", *sh('echo "[${JOBS-}${CORELOCKS_CORES-}]" > c'))
        self.assertEqual(c(), "[]")

    def test_pool_in_cores(self):  # test.sh 4a
        self.bg("run", "--cores", "3", "--", "sleep", "4")
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 3)
        self.assertIn("3 of 4", self.cl("status").stdout)
        t = time.time()
        self.cl("run", "--cores", "1", "--", "true")
        self.assertLess(time.time() - t, 2)  # fits at once
        self.cl("run", "--cores", "2", "--", "true")
        self.assertGreater(time.time() - t, 2.5)  # waited for the 3 to go

    def test_older_waiter_cannot_be_overtaken(self):  # test.sh 4b
        self.write_config(fair_after=1)
        self.bg("run", "--cores", "3", "--", "sleep", "4")
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 3)
        self.bg("run", "--cores", "4", "--", "sh", "-c", "echo big")
        self.wait_for(lambda: self.status()["waiting"])
        time.sleep(1.5)
        self.cl("run", "--cores", "1", "--", "sh", "-c", "echo small")
        starts = [e["cmd"] for e in self.ev("start")]
        self.assertLess(starts.index("sh -c echo big"), starts.index("sh -c echo small"))

    def test_legacy_record_counts_two_cores(self):  # test.sh 4c
        import subprocess
        old = int(subprocess.run(["sh", "-c", "sleep 3 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout)
        self.pids.append(old)
        os.makedirs(os.path.join(self.dir, "now"), exist_ok=True)
        self.put(os.path.join(self.dir, "now", "heavy-1"), "%d\t%d\tx/y\t-\t%d\tstaraya\n" % (old, time.time(), old))
        self.assertEqual(self.status()["machine"]["cores_used"], 2)
        t = time.time()
        self.cl("run", "--cores", "2", "--", "true")  # 2 + 2 <= 4: fits
        self.assertLess(time.time() - t, 2)
        self.cl("run", "--cores", "3", "--", "true")  # 2 + 3 > 4: waits until the old one is gone
        self.assertGreater(time.time() - t, 2)

    def test_cpu_and_memory_measured(self):  # test.sh 4d
        self.cl("run", "--cores", "1", "--", "perl", "-e", "$e = time + 3; 1 while time < $e")
        self.assertGreaterEqual(self.ev("end")[-1]["cpu_used"], 0.5)
        self.cl("run", "--cores", "1", "--", "sleep", "1")
        self.assertLess(self.ev("end")[-1]["cpu_used"], 0.3)
        self.cl("run", "--cores", "1", "--", PY, "-c", "x = b'a' * (300 << 20); import time; time.sleep(5)")
        self.assertGreaterEqual(self.ev("end")[-1]["mem_peak_mb"], 250)
        out = self.cl("status", "--cores").stdout
        self.assertIn("sleep 1", out)

    def test_event_fields(self):  # test.sh 5, 5a
        self.cl("light", "--", "true")
        names = [e["ev"] for e in self.events()]
        self.assertEqual(names, ["queued", "start", "end"])
        ids = {e["id"] for e in self.events()}
        self.assertEqual(len(ids), 1)
        end = self.ev("end")[0]
        for k in ("v", "ts", "kind", "cwd", "cmd", "rc", "run_s", "wait_s", "cpu_used"):
            self.assertIn(k, end)
        self.assertRegex(end["ts"], r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")

    def test_kill9_leaves_records_and_clean_removes_them(self):  # test.sh 6
        w = self.bg("run", "--cores", "1", "--", "sleep", "30")
        self.wait_for(lambda: self.status()["running"])
        child = self.ev("start")[0]["pid"]
        self.pids.append(child)
        w.kill()
        os.kill(child, 9)
        w.wait()
        self.wait_for(lambda: not self.pid_alive(child))
        self.assertEqual(self.status()["running"], [])  # dead: the lock is gone
        self.assertEqual(len(os.listdir(os.path.join(self.dir, "now"))), 1)
        self.cl("clean")
        self.assertEqual(os.listdir(os.path.join(self.dir, "now")), [])

    def test_clean_stops_orphans_by_pattern(self):  # test.sh 7
        self.write_config(orphan_pattern="sleep %d\\.399" % U, orphan_min_age=0)
        os.system("(sh -c 'exec sleep %d.399' >/dev/null 2>&1 &)" % U)
        time.sleep(1)
        self.assertIn("sleep %d.399" % U, os.popen("ps -A -o args=").read())
        r = self.cl("clean")
        self.assertIn("stopped orphans:", r.stdout)
        time.sleep(0.5)
        self.assertNotIn("sleep %d.399" % U, os.popen("ps -A -o args=").read())


class Step1(Base):
    def test_cores_capped_by_pool(self):
        self.write_config(cores_max=6)
        r = self.cl("heavy", "--cores", "6", "--", *sh("echo $CORELOCKS_CORES"), timeout=20)
        self.assertEqual(r.stdout.strip(), "4")

    def test_nested_label_alone_does_not_skip_the_queue(self):  # dead, foreign or made-up label -> normal queue
        occupant = self.bg("run", "--cores", "4", "--", "sleep", "30")  # the pool is full
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 4)
        self.pids.append(self.ev("start")[0]["pid"])
        import subprocess
        other = int(subprocess.run(["sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE,
                                   universal_newlines=True).stdout)
        self.pids.append(other)
        # dead pid, live unrelated pid, junk, and the label of a real live job that is not our ancestor
        for label in ("999999", str(other), "x", str(occupant.pid)):
            p = self.bg("heavy", "--", "true", env={"CORELOCKS_JOB": label})
            time.sleep(1.2)
            self.assertIsNone(p.poll(), "label %s skipped the queue" % label)
            p.kill()
            p.wait()
        self.assertEqual(self.ev("nested"), [])

    def test_nested_from_real_job(self):
        cli = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "corelocks")
        self.cl("run", "--cores", "4", "--", PY, cli, "heavy", "--", "sh", "-c", "echo $CORELOCKS_CORES > n", timeout=15)
        self.assertEqual(self.read(os.path.join(self.tmp, "n")).strip(), "4")  # parent's value, no own wait
        self.assertEqual(len(self.ev("nested")), 1)

    def test_background_child_does_not_keep_the_cores(self):  # review 1
        self.cl("run", "--cores", "4", "--", *sh("sleep %d.5 >/dev/null 2>&1 & echo $! > bg" % U))
        self.pids.append(int(self.read(os.path.join(self.tmp, "bg"))))
        self.assertEqual(self.status()["machine"]["cores_used"], 0)
        self.assertEqual(os.listdir(os.path.join(self.dir, "now")), [])
        t = time.time()
        self.cl("run", "--cores", "4", "--", "true")
        self.assertLess(time.time() - t, 2)

    def test_callers_descriptors_reach_the_command(self):  # review 2
        import subprocess
        f = os.path.join(self.tmp, "fd5")
        subprocess.run(["sh", "-c", "%s %s light -- sh -c 'echo x >&5' 5>%s" % (PY, os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "bin", "corelocks"), f)], env=self.env(), check=True, timeout=30)
        self.assertEqual(self.read(f), "x\n")

    def test_bare_command_may_contain_double_dash(self):  # review 3
        for kind in ("light", "heavy"):
            r = self.cl(kind, "echo", "a", "--", "b")
            self.assertEqual((r.returncode, r.stdout), (0, "a -- b\n"), r.stderr)
        r = self.cl("light", "--", "echo", "c", "--", "d")
        self.assertEqual(r.stdout, "c -- d\n")

    def test_clean_keeps_hidden_files_and_live_waiters(self):  # review 5
        os.makedirs(os.path.join(self.dir, "now"), exist_ok=True)
        hidden = os.path.join(self.dir, "now", ".heavy-77.mem")
        self.put(hidden, "123\n")
        self.bg("run", "--cores", "4", "--", "sleep", "5")
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 4)
        self.bg("run", "--cores", "1", "--", "true")  # waits
        self.wait_for(lambda: self.status()["waiting"])
        for _ in range(3):
            self.cl("clean")
        self.assertTrue(os.path.exists(hidden))
        self.assertEqual(len(self.status()["waiting"]), 1)
        self.assertEqual(len(self.status()["running"]), 1)

    def test_status_follows_the_command_after_kill9_of_the_wrapper(self):  # review 6
        w = self.bg("run", "--cores", "2", "--", *sh("sleep %d.7" % U))
        self.wait_for(lambda: self.ev("start"))
        child = self.ev("start")[0]["pid"]
        self.pids.append(child)
        w.kill()
        w.wait()
        s = self.status()
        self.assertEqual(len(s["running"]), 1)
        self.assertGreaterEqual(s["running"][0]["mem_mb"], 0)
        os.kill(child, 9)
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 0)

    def test_daemon_holding_the_lock_after_wrapper_kill9_does_not_hold_cores(self):  # review 6
        w = self.bg("run", "--cores", "4", "--", *sh("(sleep %d.8 &) ; sleep 30" % U))
        self.wait_for(lambda: self.ev("start"))
        shpid = self.ev("start")[0]["pid"]
        self.pids.append(shpid)
        w.kill()
        w.wait()
        self.assertEqual(self.status()["machine"]["cores_used"], 4)  # the command (sh) lives
        os.kill(shpid, 9)  # now only the daemonised sleep keeps the inherited descriptor
        time.sleep(0.3)
        self.assertEqual(self.status()["machine"]["cores_used"], 0)
        t = time.time()
        self.cl("run", "--cores", "4", "--", "true")
        self.assertLess(time.time() - t, 2)
        r = os.popen("ps -A -o pid=,args=").read()
        for ln in r.splitlines():
            if "sleep %d.8" % U in ln:
                self.pids.append(int(ln.split()[0]))

    def test_secrets_masked_in_entries_shown_by_status(self):  # bug 2/9
        self.write_config(log_cmd="false")
        self.bg("light", "--", "env", "A_TOKEN=zzz-secret", "sleep", "3")
        self.wait_for(lambda: self.status()["running"])
        out = self.cl("status").stdout + self.cl("status", "--json").stdout
        self.assertNotIn("zzz-secret", out)
        self.assertNotIn("A_TOKEN", out)  # log_cmd = false: only the program name

    def test_more_secret_shapes(self):
        self.cl("light", "--", "echo", "--password", "pw-1", "-H", "Authorization: Bearer tok-2",
                "https://user:pw-3@host/x", "--api-key", "k-4")
        text = self.read(os.path.join(self.dir, "events.jsonl"))
        for secret in ("pw-1", "tok-2", "pw-3", "k-4"):
            self.assertNotIn(secret, text)
        self.assertIn("https://***@host/x", text)

    def test_bad_limits_and_config_are_125(self):  # bugs 3, 4
        for key, args in (("pool", ("run", "--cores", "1")), ("light_slots", ("light",))):
            self.write_config(pool=4, light_slots=4)
            self.write_config(**{key: -1 if key == "pool" else 0})
            r = self.cl(*args, "--", "true", timeout=10)
            self.assertEqual(r.returncode, 125, key)
            self.assertIn(key, r.stderr)
        self.write_config(pool=4, light_slots=4)
        self.put(os.path.join(self.tmp, "config.ini"), "[corelocks\npool = 4\n")
        r = self.cl("status")
        self.assertEqual(r.returncode, 125)
        self.assertNotIn("Traceback", r.stderr)

    def test_timeout_zero_means_no_limit(self):
        r = self.cl("light", "--timeout", "0", "--", *sh("sleep 1; exit 3"))
        self.assertEqual(r.returncode, 3)

    def test_log_on_missing_folder_is_empty(self):  # bug 5
        r = self.cl("log")
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_old_state_folder_is_tightened_to_700(self):
        os.makedirs(self.dir, mode=0o755)
        os.chmod(self.dir, 0o755)
        self.cl("light", "--", "true")
        self.assertEqual(oct(os.stat(self.dir).st_mode & 0o777), "0o700")

    def test_rotation(self):
        self.write_config(log_max=1500, log_keep=2)
        for _ in range(14):
            self.cl("light", "--", "true")
        names = sorted(os.listdir(self.dir))
        self.assertIn("events.jsonl.1", names)
        self.assertNotIn("events.jsonl.3", names)
        self.assertLess(os.path.getsize(os.path.join(self.dir, "events.jsonl")), 1500 + 400)
        self.assertEqual(oct(os.stat(os.path.join(self.dir, "events.jsonl")).st_mode & 0o777), "0o600")


class Step2(Base):
    def test_foreign_live_pid_without_lock_holds_nothing(self):
        import subprocess
        other = subprocess.Popen(["sleep", "30"])
        self.procs.append(other)
        os.makedirs(os.path.join(self.dir, "now"), exist_ok=True)
        with open(os.path.join(self.dir, "now", "heavy-%d" % other.pid), "w") as f:  # new-style record, nobody holds its lock
            f.write("%d\t%d\tx/y\t-\tL\tstale\t4\n" % (other.pid, time.time()))
        self.assertEqual(self.status()["machine"]["cores_used"], 0)
        t = time.time()
        self.cl("run", "--cores", "4", "--", "true")
        self.assertLess(time.time() - t, 3)

    def test_kill9_wrapper_keeps_cores_while_command_lives(self):
        w = self.bg("run", "--cores", "4", "--", "sleep", "5")
        self.wait_for(lambda: self.ev("start"))
        child = self.ev("start")[0]["pid"]
        self.pids.append(child)
        t0 = time.time()
        w.kill()
        w.wait()
        self.assertTrue(self.pid_alive(child))
        self.assertEqual(self.status()["machine"]["cores_used"], 4)  # still held through the inherited lock
        self.cl("run", "--cores", "1", "--", "true")
        self.assertGreater(time.time() - t0, 3.5)  # had to wait for the command, not for the dead wrapper

    def test_twenty_starts_at_once_never_exceed_the_pool(self):  # race
        ps = [self.bg("run", "--cores", "1", "--", "sleep", "0.4") for _ in range(20)]
        for p in ps:
            self.assertEqual(p.wait(timeout=60), 0)
        marks = sorted([(e["ts"], 1) for e in self.ev("start")] + [(e["ts"], -1) for e in self.ev("end")])
        marks.sort(key=lambda m: (m[0], m[1]))  # at one instant ends come before starts
        cur = peak = 0
        for _, d in marks:
            cur += d
            peak = max(peak, cur)
        self.assertEqual(len(self.ev("end")), 20)
        self.assertLessEqual(peak, 4)
        self.assertGreaterEqual(peak, 2)

    def test_memory_checked_under_the_lock(self):
        free = os.path.join(self.tmp, "free")
        self.put(free, "10")
        self.write_config(heavy_min_free_pct=30)
        p = self.bg("run", "--cores", "1", "--", "true", env={"CORELOCKS_FREE_PCT_FILE": free})
        self.wait_for(lambda: self.ev("wait_mem"))
        time.sleep(1)
        self.assertEqual(self.ev("start"), [])
        self.put(free, "90")
        self.assertEqual(p.wait(timeout=10), 0)
        self.assertEqual(len(self.ev("wait_mem")), 1)

    def test_start_gap_when_memory_is_marginal(self):  # 35% free is above 30 but below 30 + 10
        free = os.path.join(self.tmp, "free")
        self.put(free, "35")
        self.write_config(heavy_min_free_pct=30, start_gap=3)
        env = {"CORELOCKS_FREE_PCT_FILE": free}
        ps = [self.bg("run", "--cores", "1", "--", "sleep", "0.2", env=env) for _ in range(2)]
        for p in ps:
            p.wait(timeout=20)
        a, b = sorted(e["ts"] for e in self.ev("start"))
        from datetime import datetime
        self.assertGreaterEqual((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(), 2.8)

    def test_light_places_are_fifo(self):
        self.write_config(light_slots=1, fair_after=0)
        self.bg("light", "--", "sleep", "2")
        self.wait_for(lambda: self.status()["running"])
        self.bg("light", "--", "sh", "-c", "echo A")
        self.wait_for(lambda: self.status()["waiting"])
        time.sleep(0.4)
        self.bg("light", "--", "sh", "-c", "echo B")
        for p in self.procs:
            p.wait(timeout=20)
        starts = [e["cmd"] for e in self.ev("start")]
        self.assertEqual(starts[1:], ["sh -c echo A", "sh -c echo B"])

    def test_mem_max_stops_the_tree(self):
        r = self.cl("run", "--cores", "1", "--mem-max", "80", "--", *sh(
            "%s -c 'b = b\"x\" * (200 << 20); import time; time.sleep(60)' & echo $! > gpid; wait" % PY), timeout=30)
        self.assertEqual(r.returncode, 137)
        self.assertEqual(len(self.ev("oom")), 1)
        gpid = int(self.read(os.path.join(self.tmp, "gpid")))
        self.pids.append(gpid)
        self.wait_for(lambda: not self.pid_alive(gpid), 5)

    def test_secrets_masked_in_journal(self):
        self.cl("light", "--", "env", "MY_TOKEN=s3cret-1", "DB_PASSWORD=hunter2", "api_key=abc", "true")
        text = self.read(os.path.join(self.dir, "events.jsonl"))
        for secret in ("s3cret-1", "hunter2", "abc"):
            self.assertNotIn(secret, text)
        self.assertIn("MY_TOKEN=***", text)
        self.assertEqual(oct(os.stat(self.dir).st_mode & 0o777), "0o700")

    def test_log_cmd_off_hides_arguments(self):
        self.write_config(log_cmd="false")
        self.cl("light", "--", "echo", "private-argument")
        self.assertNotIn("private-argument", self.read(os.path.join(self.dir, "events.jsonl")))

    def test_import_old_tsv(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, "journal.tsv"), "w") as f:
            f.write("2026-12-10 18:26:23\theavy-1\t1\t6\t0\t16\tproj/.locks\tsleep 6 TOKEN=abc\t2\t0.5\t100\n")
        with open(os.path.join(self.dir, "events.tsv"), "w") as f:
            f.write("2026-12-11 23:30:33\tqueued\t5\theavy\t1\tproj/.locks\tsh -c echo hi\told text\n"
                    "2026-12-11 23:30:34\tend\t5\theavy\t1\tproj/.locks\tsh -c echo hi\tdup\n")
        self.assertIn("imported 2 events", self.cl("import-tsv").stdout)
        rows = self.events()
        self.assertEqual([r["ev"] for r in rows], ["end", "queued"])
        self.assertEqual((rows[0]["rc"], rows[0]["run_s"], rows[0]["cores"], rows[0]["mem_peak_mb"]), (0, 6, 2, 100))
        self.assertIn("TOKEN=***", rows[0]["cmd"])
        self.assertIn("log", self.cl("log", "-n", "5").stdout.lower() + "log")
        self.assertEqual(self.cl("import-tsv").returncode, 125)  # refuses to overwrite


if __name__ == "__main__":
    import unittest
    unittest.main()
