"""Written from the requirements, not from the code: timestamps with a
zone, secrets and file modes, bash-era compatibility, config values, exit codes and stdio, `status --json`, `log` and
`import-tsv` on real-format fixtures. """
import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from base import BIN, Base  # noqa: E402
from corelocks import journal  # noqa: E402
from corelocks.pool import flock_open, is_held  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
SLOTS = os.path.join(os.path.dirname(HERE), "slots.sh")  # the bash scheme, only executed with --take on a temp dir


def sh(script):
    return ["sh", "-c", script]


def parse(ts):
    return datetime.datetime.fromisoformat(ts)  # aware: raises on a missing offset when compared with an aware one


class Raw(Base):
    """Run the CLI with a hand-made environment (no CORELOCKS_DIR unless asked)."""

    def raw(self, args, env, **kw):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("CORELOCKS_", "SLOT_")) and k not in
             ("CORES", "JOBS", "LOCKS_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "CORES_MAX", "POOL")}
        e.update(env)
        return subprocess.run([PY, BIN] + list(args), env=e, cwd=self.tmp, universal_newlines=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=kw.pop("timeout", 60), **kw)


# ---------------------------------------------------------------- time with a zone

class TimeZones(Base):
    def test_ts_carries_the_offset_of_the_zone(self):
        for tz, off in (("Asia/Tokyo", "+09:00"), ("America/Los_Angeles", "-08:00"), ("Europe/Berlin", "+01:00"),
                        ("UTC", "+00:00")):
            self.cl("light", "--", "true", env={"TZ": tz})
            self.assertTrue(self.events()[-1]["ts"].endswith(off), (tz, self.events()[-1]["ts"]))

    def test_order_is_chronological_when_the_zone_changes(self):
        for tz in ("Asia/Tokyo", "America/Los_Angeles", "Asia/Tokyo", "Europe/Berlin"):
            self.cl("light", "--", "true", env={"TZ": tz})
            time.sleep(0.05)
        ev = self.events()
        self.assertEqual(len(ev), 12)
        instants = [parse(e["ts"]) for e in ev]
        self.assertEqual(instants, sorted(instants))  # file order == time order, whatever the offset strings say
        self.assertGreater(len({e["ts"][-6:] for e in ev}), 2)
        by_text = [e["ts"] for e in ev]
        self.assertNotEqual(by_text, sorted(by_text))  # the text order would be wrong: the test is meaningful
        # `log` prints in file order, which is time order
        out = self.cl("log", "-n", "50", "--json").stdout.splitlines()
        self.assertEqual([json.loads(l)["ts"] for l in out], by_text)

    def test_wait_is_measured_in_real_seconds_across_a_zone_change(self):
        self.bg("run", "--cores", "4", "--", "sleep", "2.5", env={"TZ": "Asia/Tokyo"})
        self.wait_for(lambda: self.ev("start"))
        self.cl("run", "--cores", "1", "--", "true", env={"TZ": "America/Los_Angeles"})
        end = self.ev("end", "true")[0]
        self.assertTrue(1 <= end["wait_s"] <= 4, end)  # not 17 h (the offset difference)
        a, b = self.ev("start")
        self.assertLess(abs((parse(b["ts"]) - parse(a["ts"])).total_seconds() - 2.5), 2)

    def test_import_of_old_local_times_uses_the_current_zone(self):
        os.makedirs(self.dir)
        self.put(os.path.join(self.dir, "journal.tsv"), "2026-12-10 18:26:13\tlight-1\t0\t0\t0\t-\tp/q\ttrue\n")
        self.cl("import-tsv", env={"TZ": "Asia/Tokyo"})
        self.assertEqual(self.events()[0]["ts"], "2026-12-10T18:26:13+09:00")


# ---------------------------------------------------------------- secrets and modes

class Secrets(Base):
    SECRETS = ("s3cr3t-a", "s3cr3t-b", "s3cr3t-c", "s3cr3t-d", "s3cr3t-e", "s3cr3t-f", "s3cr3t-g", "s3cr3t-h")

    def test_mask_function_kinds(self):
        cases = {
            "TOKEN=abc run": "TOKEN=*** run",
            "GITHUB_TOKEN=abc": "GITHUB_TOKEN=***",
            "API_KEY=abc x": "API_KEY=*** x",
            "SECRET=abc": "SECRET=***",
            "DB_PASSWORD=abc": "DB_PASSWORD=***",
            "MY_PASS=abc": "MY_PASS=***",
            "curl --token=abc url": "curl --token=*** url",
            "tool --api-key=abc --x": "tool --api-key=*** --x",
            "a b KEY=abc c d": "a b KEY=*** c d",  # in the middle of a command
            "env password=abc cmd": "env password=*** cmd",  # case-insensitive
            "A=1 B=2": "A=1 B=2",  # ordinary variables stay readable
            "make -j8 TARGET=x": "make -j8 TARGET=x",
            "TOKEN=abc KEY=def": "TOKEN=*** KEY=***",  # two in one command
        }
        for src, want in cases.items():
            self.assertEqual(journal.mask(src), want)

    def test_every_kind_is_masked_in_every_event_and_in_log(self):
        s = self.SECRETS
        self.cl("light", "--", "env", "A_TOKEN=" + s[0], "API_KEY=" + s[1], "MY_SECRET=" + s[2], "DB_PASSWORD=" + s[3],
                "true", "--token=" + s[4], "--api-key=" + s[5], "mid", "KEY=" + s[6], "tail", "PASS=" + s[7])
        self.cl("heavy", "--cores", "1", "--", "env", "X_TOKEN=" + s[0], "true")
        files = [os.path.join(self.dir, f) for f in os.listdir(self.dir) if f.startswith("events.jsonl")]
        text = "".join(self.read(f) for f in files) + self.cl("log", "-n", "99").stdout
        for secret in s:
            self.assertNotIn(secret, text)
        self.assertEqual(len(self.ev("end")), 2)
        self.assertIn("--token=***", text)
        self.assertIn("mid KEY=*** tail", text)

    def test_secret_is_masked_before_the_200_char_cut(self):
        self.cl("light", "--", "env", "x" * 190, "TOKEN=" + "S" * 40, "true")
        text = self.read(os.path.join(self.dir, "events.jsonl"))
        self.assertNotIn("SSSS", text)

    def test_status_does_not_show_secrets(self):
        self.bg("light", "--", "env", "MY_TOKEN=s3cr3t-z", "sleep", "3")
        self.wait_for(lambda: self.status()["running"])
        self.assertNotIn("s3cr3t-z", self.cl("status").stdout + self.cl("status", "--json").stdout)

    def test_finished_jobs_leave_no_record_behind(self):
        for _ in range(3):
            self.cl("light", "--", "true")
            self.cl("run", "--cores", "1", "--", "true")
        self.assertEqual(os.listdir(os.path.join(self.dir, "now")), [])

    def test_modes_of_folder_and_all_files(self):
        self.write_config(log_max=1500, log_keep=2)  # also covers rotated files
        self.bg("run", "--cores", "4", "--", "sleep", "3")
        self.wait_for(lambda: self.status()["running"])
        self.bg("run", "--cores", "1", "--", "true")  # a waiting entry exists now
        self.wait_for(lambda: self.status()["waiting"])
        self.check_modes()
        for p in self.procs:
            p.wait(timeout=20)
        for _ in range(10):
            self.cl("light", "--", "true")
        self.assertIn("events.jsonl.1", os.listdir(self.dir))
        self.check_modes()

    def check_modes(self):
        seen = []
        for root, dirs, files in os.walk(self.dir):
            for d in dirs + ([""] if root == self.dir else []):
                p = os.path.join(root, d) if d else root
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o700, p)
            for f in files:
                p = os.path.join(root, f)
                seen.append(f)
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600, p)
        for f in (".pool.lock", ".last-start"):
            self.assertIn(f, seen)

    def test_state_dir_made_with_700_even_under_a_loose_umask(self):
        self.cl("light", "--", "true")  # CLI sets its own umask: nothing depends on the caller's
        shutil.rmtree(self.dir)
        subprocess.run(["sh", "-c", "umask 000; exec \"$@\"", "x", PY, BIN, "light", "--", "true"], env=self.env(),
                       cwd=self.tmp)
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(self.dir, "events.jsonl")).st_mode & 0o777, 0o600)


# ---------------------------------------------------------------- compatibility with the bash scheme

class BashCompat(Base):
    def old_record(self, kind, n, pid, cores):
        """What run.sh writes: pid, start, dir, JOBS, command pid, cmd, CORES (field 5 is a pid, no mark)."""
        os.makedirs(os.path.join(self.dir, "now"), exist_ok=True)
        self.put(os.path.join(self.dir, "now", "%s-%s" % (kind, n)),
                 "%d\t%d\tx/y\t-\t%d\told cmd\t%s\n" % (pid, time.time(), pid, cores))

    def sleeper(self, secs):
        # detached (re-parented to init) so it is reaped and a finished one is not a zombie that still answers kill -0
        pid = int(subprocess.run(["sh", "-c", "sleep %s >/dev/null 2>&1 & echo $!" % secs], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout)
        self.pids.append(pid)
        return pid

    def test_python_reads_bash_records(self):
        a, b = self.sleeper(30), self.sleeper(30)
        self.old_record("heavy", 1, a, 3)
        self.old_record("heavy", 2, b, "-")  # no cores in the record: counts as 2
        self.old_record("light", 1, b, "-")
        s = self.status()
        self.assertEqual(s["machine"]["cores_used"], 5)
        self.assertEqual(s["machine"]["light_used"], 1)
        self.assertEqual(sorted(j["kind"] for j in s["running"]), ["heavy", "heavy", "light"])
        self.assertEqual(sorted((j["cores"] or 0) for j in s["running"] if j["kind"] == "heavy"), [0, 3])

    def test_dead_bash_record_counts_for_nothing(self):
        p = subprocess.Popen(["true"])
        p.wait()
        self.old_record("heavy", 1, p.pid, 4)
        self.assertEqual(self.status()["machine"]["cores_used"], 0)

    def test_bash_light_record_holds_a_light_place(self):
        self.write_config(light_slots=1)
        self.old_record("light", 1, self.sleeper(2.5), "-")
        t = time.time()
        self.assertEqual(self.cl("light", "--", "true").returncode, 0)
        self.assertGreater(time.time() - t, 1.5)

    def test_python_wait_entry_has_the_bash_layout(self):
        self.bg("run", "--cores", "4", "--", "sleep", "3")
        self.wait_for(lambda: self.status()["running"])
        w = self.bg("run", "--cores", "2", "--", "true")
        self.wait_for(lambda: self.status()["waiting"])
        f = self.read(os.path.join(self.dir, "wait", str(w.pid))).rstrip("\n").split("\t")
        self.assertEqual(len(f), 5)
        self.assertEqual((f[3], f[4]), ("2", "L"))  # bash reads field 4 as the core count
        float(f[0])

    def test_python_record_has_seven_fields_and_the_mark(self):
        self.bg("run", "--cores", "3", "--", "sleep", "3")
        self.wait_for(lambda: self.status()["running"])
        (name,) = os.listdir(os.path.join(self.dir, "now"))
        f = self.read(os.path.join(self.dir, "now", name)).rstrip("\n").split("\t")
        self.assertEqual(len(f), 7)
        self.assertTrue(name.startswith("heavy-"))
        self.assertRegex(f[3], r"^\d+:\d+$")  # command pid and its start time (field "jobs" in the bash layout)
        self.assertEqual((f[4], f[6]), ("L", "3"))
        self.assertTrue(f[0].isdigit() and f[1].isdigit())

    def take(self, pool, want, since=None, fair_after=None):
        me = self.sleeper(30)  # a live pid that stays alive: it is the "bash job" of the new record
        env = dict(os.environ, LOCKS_DIR=self.dir)
        if fair_after is not None:
            env["FAIR_AFTER"] = str(fair_after)
        r = subprocess.run(["bash", SLOTS, "--take", str(pool), str(want), str(me), str(since or int(time.time())),
                            "x/y", "bash cmd"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        return r, me

    @unittest.skipUnless(os.path.exists(SLOTS), "no bash scheme here")
    def test_bash_sees_python_cores(self):
        self.bg("run", "--cores", "3", "--", "sleep", "6")
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 3)
        r, _ = self.take(4, 2)
        self.assertEqual(r.returncode, 1)  # 3 + 2 > 4
        r, me = self.take(4, 1)
        self.assertEqual(r.returncode, 0)  # 3 + 1 <= 4
        self.assertEqual(self.status()["machine"]["cores_used"], 4)  # and Python sees the bash record at once
        f = self.read(os.path.join(self.dir, "now", "heavy-%d" % me)).rstrip("\n").split("\t")
        self.assertEqual(len(f), 7)
        self.assertEqual(f[6], "1")

    @unittest.skipUnless(os.path.exists(SLOTS), "no bash scheme here")
    def test_bash_ignores_python_waiters_as_documented(self):
        # DESIGN.md: bash reads wait field 4 as "cores\tL", so it does not see a Python waiter. A newer bash job may
        # therefore overtake an old Python waiter during the overlap. Pinned here so a change is noticed.
        self.bg("run", "--cores", "3", "--", "sleep", "6")
        self.wait_for(lambda: self.status()["machine"]["cores_used"] == 3)
        self.bg("run", "--cores", "2", "--", "true")
        self.wait_for(lambda: self.status()["waiting"])
        time.sleep(1.1)
        r, _ = self.take(4, 1, since=int(time.time()) + 5, fair_after=1)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


# ---------------------------------------------------------------- the lock on a file that lockf deleted

class InodeCheck(unittest.TestCase):
    def test_waiter_never_ends_up_with_a_lock_on_a_deleted_file(self):
        d = tempfile.mkdtemp(prefix="corelocks-inode.")
        try:
            path = os.path.join(d, "pool.lock")
            for _ in range(25):
                a = flock_open(path)
                got = []
                t = threading.Thread(target=lambda: got.append(flock_open(path, timeout=5, poll=0.002)))
                t.start()
                time.sleep(0.01)  # the waiter is polling the old inode
                os.unlink(path)  # what lockf does when its command ends (no -k) ...
                os.close(a)  # ... and then the lock goes
                t.join()
                (b,) = got
                self.assertIsNotNone(b)
                self.assertEqual(os.fstat(b).st_ino, os.stat(path).st_ino)  # it holds the file that exists now
                self.assertIsNone(flock_open(path, timeout=0.05))  # so nobody else can: no two holders
                self.assertTrue(is_held(path))
                os.close(b)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_is_held_of_a_missing_file_is_unknown_not_free(self):
        self.assertIsNone(is_held("/nonexistent/corelocks/x"))

    def test_a_job_whose_record_file_was_deleted_is_not_counted(self):
        # the record of a running job removed from under it: the kernel lock survives on the orphan inode but a
        # path-based reader sees "no file" and counts nothing, so `clean` and `status` never trust it
        d = tempfile.mkdtemp(prefix="corelocks-inode.")
        try:
            p = os.path.join(d, "heavy-1")
            fd = flock_open(p)
            os.unlink(p)
            self.assertIsNone(is_held(p))
            os.close(fd)
        finally:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- config

class ConfigValues(Raw):
    def started_cores(self):
        return [e["cores"] for e in self.ev("start")]

    def test_cores_env_zero_negative_and_garbage(self):
        for val in ("0", "-1", "abc", "", "2.5"):
            shutil.rmtree(self.dir, ignore_errors=True)
            r = self.cl("heavy", "--", "true", env={"CORES": val})
            self.assertNotIn("Traceback", r.stderr, val)
            self.assertIn(r.returncode, (0, 125), (val, r.stderr))
            if r.returncode == 0:  # a safe default: at least one core, never more than the pool
                self.assertTrue(1 <= self.started_cores()[0] <= 4, (val, self.started_cores()))
            else:
                self.assertIn("corelocks:", r.stderr)

    def test_cores_option_zero_negative_and_garbage(self):
        for val in ("0", "-1", "abc"):
            r = self.cl("run", "--cores", val, "--", "true")
            self.assertNotIn("Traceback", r.stderr, val)
            self.assertIn(r.returncode, (0, 125), (val, r.stderr))
            if r.returncode == 0:
                self.assertEqual(self.ev("start")[-1]["cores"], 1)
            else:
                self.assertIn("corelocks:", r.stderr)

    def test_cores_larger_than_pool_and_cores_max(self):
        self.write_config(cores_max=2)
        self.cl("heavy", "--cores", "9", "--", "true")
        self.assertEqual(self.ev("start")[-1]["cores"], 2)
        self.write_config(cores_max=0)  # nonsense: still starts, with one core
        self.assertEqual(self.cl("heavy", "--cores", "9", "--", "true").returncode, 0)
        self.assertEqual(self.ev("start")[-1]["cores"], 1)
        self.write_config(cores_max=99, pool=2)
        self.cl("heavy", "--cores", "9", "--", "true")
        self.assertEqual(self.ev("start")[-1]["cores"], 2)

    def test_pool_above_ncpu_does_not_crash(self):
        # `doctor` checks "pool <= ncpu", not the run: the queue just uses the number.
        self.write_config(pool=(os.cpu_count() or 2) + 10)
        r = self.cl("run", "--cores", "1", "--", "true")
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn(r.returncode, (0, 125))
        self.assertEqual(self.status()["machine"]["pool"], (os.cpu_count() or 2) + 10)

    def test_pool_zero_means_ncpu_minus_two(self):
        self.write_config(pool=0)
        self.assertEqual(self.status()["machine"]["pool"], max(1, (os.cpu_count() or 2) - 2))

    def test_bad_values_are_a_clean_125(self):
        for key, val in (("pool", "abc"), ("light_slots", "x"), ("poll", "fast"), ("nice", "n"), ("bogus_key", "1")):
            self.write_config(**{key: val})
            r = self.cl("light", "--", "true")
            self.assertEqual(r.returncode, 125, (key, r.stdout, r.stderr))
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("corelocks:", r.stderr)
            self.cfg_extra.pop(key)
        for bad in ("abc", "5x", "-1", ""):
            r = self.cl("light", "--timeout", bad, "--", "true")
            self.assertEqual(r.returncode, 125, bad)
            self.assertNotIn("Traceback", r.stderr)

    def test_broken_config_file_syntax_is_125(self):
        self.put(os.path.join(self.tmp, "config.ini"), "[corelocks\npool = 4\n")
        r = self.cl("status")
        self.assertEqual(r.returncode, 125, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_missing_config_file_means_defaults(self):
        os.unlink(os.path.join(self.tmp, "config.ini"))
        s = self.status()["machine"]
        self.assertEqual((s["light_slots"], s["pool"]), (4, max(1, (os.cpu_count() or 2) - 2)))

    def test_nonpositive_pool_or_light_slots_do_not_hang(self):
        for key, args in (("pool", ("run", "--cores", "1")), ("light_slots", ("light",))):
            self.write_config(**{key: -1 if key == "pool" else 0})
            p = subprocess.Popen([PY, BIN] + list(args) + ["--", "true"], env=self.env(), cwd=self.tmp,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.procs.append(p)
            try:
                rc = p.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                self.fail("%s=%s: the job waits for ever" % (key, self.cfg_extra[key]))
            self.assertIn(rc, (0, 125))

    def test_corelocks_env_beats_the_ini_file(self):
        self.write_config(pool=4, light_slots=2)
        m = json.loads(self.cl("status", "--json", env={"CORELOCKS_POOL": "3", "CORELOCKS_LIGHT_SLOTS": "7"}).stdout)
        self.assertEqual((m["machine"]["pool"], m["machine"]["light_slots"]), (3, 7))
        r = self.cl("light", "--", "sh", "-c", "echo hi", env={"CORELOCKS_LOG_CMD": "false"})
        self.assertEqual(r.stdout, "hi\n")
        self.assertEqual(self.ev("end")[-1]["cmd"], "sh")  # bool read from the environment
        self.cl("heavy", "--", "sh", "-c", "echo $JOBS > j", env={"CORELOCKS_EXPORT_JOBS": "JOBS"})
        self.assertEqual(self.read(os.path.join(self.tmp, "j")).strip(), "1")

    def test_corelocks_env_beats_legacy_env(self):
        self.write_config(pool=16, cores_max=6)
        m = json.loads(self.cl("status", "--json", env={"POOL": "5", "CORELOCKS_POOL": "3"}).stdout)
        self.assertEqual(m["machine"]["pool"], 3)
        m = json.loads(self.cl("status", "--json", env={"POOL": "5"}).stdout)
        self.assertEqual(m["machine"]["pool"], 5)

    def test_legacy_variables_are_synonyms(self):
        self.write_config(pool=16, cores_max=6)
        self.cl("heavy", "--", *sh("echo $CORELOCKS_CORES > c"), env={"CORES": "5"})
        self.assertEqual(self.read(os.path.join(self.tmp, "c")).strip(), "5")
        self.cl("heavy", "--", *sh("echo $CORELOCKS_CORES > c"), env={"CORES": "5", "CORES_MAX": "3"})
        self.assertEqual(self.read(os.path.join(self.tmp, "c")).strip(), "3")
        self.write_config(export_jobs="JOBS")
        self.cl("heavy", "--cores", "2", "--", *sh("echo $JOBS > c"), env={"JOBS": "9"})  # the caller's JOBS wins
        self.assertEqual(self.read(os.path.join(self.tmp, "c")).strip(), "9")
        r = self.cl("light", "--", "sleep", "30", env={"SLOT_TIMEOUT": "1s"})  # one variable for both kinds
        self.assertEqual(r.returncode, 124)
        r = self.cl("heavy", "--", "sleep", "30", env={"SLOT_TIMEOUT": "1s"})
        self.assertEqual(r.returncode, 124)
        self.assertEqual([e["limit_s"] for e in self.ev("limit")], [1, 1])

    def test_legacy_fair_after_and_slot_poll(self):
        self.write_config(poll=3)
        self.bg("light", "--", "sleep", "1.5")
        self.wait_for(lambda: self.status()["running"])
        self.write_config(light_slots=1)
        t = time.time()
        self.cl("light", "--", "true", env={"SLOT_POLL": "0.1"})
        self.assertLess(time.time() - t, 2.4)  # polled every 0.1 s, not every 3 s

    def test_state_dir_resolution_order(self):
        a, b, c = (os.path.join(self.tmp, n) for n in "abc")
        cfg = {"CORELOCKS_CONFIG": os.path.join(self.tmp, "config.ini")}
        self.raw(["light", "--", "true"], dict(cfg, LOCKS_DIR=a))  # legacy name
        self.assertTrue(os.path.exists(os.path.join(a, "events.jsonl")))
        self.raw(["light", "--", "true"], dict(cfg, LOCKS_DIR=a, CORELOCKS_DIR=b))  # the new name wins
        self.assertTrue(os.path.exists(os.path.join(b, "events.jsonl")))
        self.assertEqual(self.read(os.path.join(a, "events.jsonl")).count("\n"), 3)
        self.raw(["light", "--", "true"], dict(cfg, XDG_STATE_HOME=c))
        self.assertTrue(os.path.exists(os.path.join(c, "corelocks", "events.jsonl")))
        h = os.path.join(self.tmp, "home")
        os.makedirs(h)
        self.raw(["light", "--", "true"], dict(cfg, HOME=h))
        self.assertTrue(os.path.exists(os.path.join(h, ".local", "state", "corelocks", "events.jsonl")))

    def test_config_path_from_xdg_config_home(self):
        x = os.path.join(self.tmp, "xdg")
        os.makedirs(os.path.join(x, "corelocks"))
        self.put(os.path.join(x, "corelocks", "config.ini"), "[corelocks]\nlight_slots = 9\n")
        r = self.raw(["status", "--json"], {"CORELOCKS_DIR": self.dir, "XDG_CONFIG_HOME": x})
        self.assertEqual(json.loads(r.stdout)["machine"]["light_slots"], 9)


# ---------------------------------------------------------------- exit codes and stdio

class ExitAndStdio(Base):
    def test_exit_codes_0_1_2_130_and_others(self):
        for kind in ("light", "heavy"):
            for code in (0, 1, 2, 3, 42, 126, 130, 255):
                r = self.cl(kind, "--", *sh("exit %d" % code))
                self.assertEqual(r.returncode, code, (kind, code))
                self.assertEqual(self.ev("end")[-1]["rc"], code)

    def test_command_killed_by_sigint_gives_130(self):
        r = self.cl("light", "--", *sh("kill -INT $$; sleep 5"))
        self.assertEqual(r.returncode, 130)
        self.assertEqual(self.ev("end")[-1]["rc"], 130)
        r = self.cl("light", "--", PY, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGINT)")
        self.assertIn(r.returncode, (130, 1))  # python turns SIGINT into KeyboardInterrupt (exit 130 since 3.8, or 1)

    def test_killed_by_other_signals_gives_128_plus_n(self):
        self.assertEqual(self.cl("light", "--", *sh("kill -KILL $$; sleep 5")).returncode, 137)
        self.assertEqual(self.cl("light", "--", *sh("kill -TERM $$; sleep 5")).returncode, 143)

    def test_sigint_to_the_wrapper_stops_the_command_and_gives_130(self):
        w = subprocess.Popen([PY, BIN, "run", "--cores", "2", "--", *sh("sleep 30 & echo $! > g; wait")], cwd=self.tmp,
                             env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(w)
        self.wait_for(lambda: self.ev("start"))
        child = self.ev("start")[0]["pid"]
        self.wait_for(lambda: os.path.exists(os.path.join(self.tmp, "g")) and self.read(os.path.join(self.tmp, "g")).strip())
        grand = int(self.read(os.path.join(self.tmp, "g")))
        self.pids += [child, grand]
        os.kill(w.pid, signal.SIGINT)
        self.assertEqual(w.wait(timeout=20), 130)
        self.assertNotIn("Traceback", w.stderr.read().decode())
        self.wait_for(lambda: not self.pid_alive(child) and not self.pid_alive(grand), 5)
        self.assertEqual(self.ev("end")[-1]["rc"], 130)
        self.assertEqual(self.status()["running"], [])  # the place is free again

    def test_sigterm_to_the_wrapper_gives_143(self):
        w = self.bg("light", "--", "sleep", "30")
        self.wait_for(lambda: self.ev("start"))
        self.pids.append(self.ev("start")[0]["pid"])
        os.kill(w.pid, signal.SIGTERM)
        self.assertEqual(w.wait(timeout=20), 143)

    def test_sigint_while_waiting_leaves_no_wait_entry(self):
        self.bg("run", "--cores", "4", "--", "sleep", "30")  # long: a slow machine must not free the place first
        self.pids.append(self.wait_for(lambda: self.ev("start"))[0]["pid"])
        w = subprocess.Popen([PY, BIN, "run", "--cores", "1", "--", "true"], cwd=self.tmp, env=self.env(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(w)
        self.wait_for(lambda: self.status()["waiting"])
        os.kill(w.pid, signal.SIGINT)
        rc = w.wait(timeout=10)
        self.assertEqual(rc, 130)
        self.assertNotIn("Traceback", w.stderr.read().decode())
        self.assertEqual(len(self.ev("cancel")), 1)
        self.assertEqual(self.status()["waiting"], [])
        self.assertEqual(os.listdir(os.path.join(self.dir, "wait")), [])
        self.assertEqual(self.ev("start"), self.ev("start")[:1])  # it never started

    def test_cannot_start_126_and_127(self):
        self.assertEqual(self.cl("light", "--", "/nonexistent/prog").returncode, 127)
        open(os.path.join(self.tmp, "noexec"), "w").close()
        r = self.cl("light", "--", os.path.join(self.tmp, "noexec"))
        self.assertEqual(r.returncode, 126)
        self.assertEqual(self.ev("end")[-1]["rc"], 126)

    def test_usage_errors_are_125_and_do_not_touch_the_queue(self):
        for args in (["run", "--", "true"], ["light"], ["heavy"], ["bogus"], ["run", "--cores", "x", "--", "true"],
                     ["light", "--timeout"]):
            self.assertEqual(self.cl(*args).returncode, 125, args)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "events.jsonl")))

    def test_stdout_and_stderr_stay_separate_and_untouched(self):
        for kind in ("light", "heavy"):
            r = self.cl(kind, "--", *sh("echo out; echo err >&2; printf 'no-newline'"))
            self.assertEqual(r.stdout, "out\nno-newline")
            self.assertEqual(r.stderr, "err\n")  # corelocks adds nothing of its own

    def test_stdin_is_passed_through(self):
        r = subprocess.run([PY, BIN, "light", "--", "cat"], input="hello\nworld\n", env=self.env(), cwd=self.tmp,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(r.stdout, "hello\nworld\n")

    def test_large_output_does_not_deadlock(self):
        r = self.cl("light", "--", PY, "-c", "import sys; sys.stdout.write('x' * 3000000); sys.stderr.write('y' * 3000000)")
        self.assertEqual((len(r.stdout), len(r.stderr), r.returncode), (3000000, 3000000, 0))

    def test_cwd_and_environment_of_the_caller(self):
        sub = os.path.join(self.tmp, "deep", "dir")
        os.makedirs(sub)
        r = subprocess.run([PY, BIN, "heavy", "--cores", "1", "--", *sh("pwd; echo $MY_VAR; echo ${CORELOCKS_DIR-unset}")],
                           env=dict(self.env(), MY_VAR="v1"), cwd=sub, stdout=subprocess.PIPE, universal_newlines=True)
        pwd, var, _ = r.stdout.split("\n")[:3]
        self.assertEqual((os.path.realpath(pwd), var), (os.path.realpath(sub), "v1"))
        self.assertEqual(self.ev("end")[-1]["cwd"], "deep/dir")

    def test_double_dash_inside_the_command_belongs_to_the_command(self):
        r = self.cl("light", "--", "echo", "--", "-n", "x")
        self.assertEqual(r.stdout, "-- -n x\n")

    def test_command_arguments_that_look_like_options(self):
        r = self.cl("light", "--", "echo", "--timeout", "--cores", "3")
        self.assertEqual(r.stdout, "--timeout --cores 3\n")


# ---------------------------------------------------------------- status --json

class StatusJson(Base):
    def test_schema_idle(self):
        s = self.status()
        self.assertEqual(sorted(s), ["machine", "running", "waiting"])
        self.assertEqual((s["running"], s["waiting"]), ([], []))
        m = s["machine"]
        self.assertEqual(sorted(m), ["adaptive", "cores_used", "free_mem_pct", "light_slots", "light_used", "load", "ncpu", "ordered_used", "pool"])
        self.assertEqual((m["pool"], m["light_slots"], m["cores_used"], m["light_used"]), (4, 4, 0, 0))
        for k in ("pool", "cores_used", "light_slots", "light_used", "ncpu", "free_mem_pct"):
            self.assertIsInstance(m[k], int, k)
        self.assertTrue(0 <= m["free_mem_pct"] <= 100)
        self.assertIsInstance(m["load"], float)
        self.assertEqual(m["ncpu"], os.cpu_count())

    def test_schema_busy(self):
        self.bg("run", "--cores", "3", "--", "sleep", "4")
        self.bg("light", "--", "sleep", "4")
        self.wait_for(lambda: len(self.status()["running"]) == 2)
        self.bg("run", "--cores", "2", "--", "true")
        s = self.wait_for(lambda: self.status() if self.status()["waiting"] else None)
        keys = ["accounted", "cmd", "cores", "cpu_pct", "dir", "elapsed_s", "kind", "mem_mb", "name"]
        for j in s["running"]:
            self.assertEqual(sorted(j), keys)
            self.assertIn(j["kind"], ("heavy", "light"))
            self.assertIsInstance(j["elapsed_s"], int)
            self.assertIsInstance(j["mem_mb"], int)
            self.assertTrue(j["name"].startswith(j["kind"] + "-"))
        heavy = [j for j in s["running"] if j["kind"] == "heavy"][0]
        light = [j for j in s["running"] if j["kind"] == "light"][0]
        self.assertEqual((heavy["cores"], light["cores"]), (3, None))
        self.assertEqual(heavy["cmd"], "sleep 4")
        self.assertEqual(heavy["dir"], "%s/%s" % (os.path.basename(os.path.dirname(os.path.realpath(self.tmp))),
                                                  os.path.basename(os.path.realpath(self.tmp))))
        (w,) = s["waiting"]
        self.assertEqual(sorted(w), ["cmd", "cores", "dir", "kind", "waited_s"])
        self.assertEqual((w["kind"], w["cores"], w["cmd"]), ("heavy", "2", "true"))
        self.assertIsInstance(w["waited_s"], int)
        self.assertEqual((s["machine"]["cores_used"], s["machine"]["light_used"]), (3, 1))

    def test_output_is_one_json_document(self):
        r = self.cl("status", "--json")
        self.assertEqual(r.stdout.count("\n"), 1)
        json.loads(r.stdout)
        self.assertEqual(r.stderr, "")

    def test_status_cores_json(self):
        self.cl("run", "--cores", "2", "--", "sleep", "1")
        self.cl("run", "--cores", "2", "--", "sleep", "1")
        s = json.loads(self.cl("status", "--cores", "--json").stdout)
        row = s["sleep 1"]
        self.assertEqual(sorted(row), ["cpu", "ordered", "peak", "runs"])
        self.assertEqual((row["runs"], row["ordered"]), (2, [2, 2]))

    def test_status_on_a_fresh_folder_creates_it_and_works(self):
        r = self.cl("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        for h in ("== Running ==", "== Waiting ==", "== Machine =="):
            self.assertIn(h, r.stdout)


# ---------------------------------------------------------------- log and import-tsv on real-format data

class Fixtures(Base):
    def lines(self, name):
        with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as fh:
            return [l for l in fh.read().split("\n") if l]

    def load(self):
        os.makedirs(self.dir)
        for n in ("journal.tsv", "events.tsv"):
            shutil.copy(os.path.join(HERE, "fixtures", n), self.dir)

    def test_import_counts_and_schema(self):
        self.load()
        j, e = self.lines("journal.tsv"), self.lines("events.tsv")
        want = len(j) + len([l for l in e if l.split("\t")[1] != "end"])
        r = self.cl("import-tsv", env={"TZ": "Europe/Berlin"})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "imported %d events" % want))
        ev = self.events()
        self.assertEqual(len(ev), want)
        for x in ev:
            self.assertEqual(x["v"], 1)
            self.assertRegex(x["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+01:00$")
            self.assertIn(x["ev"], ("end", "queued", "start", "nested"))
            self.assertIn(x["kind"], ("heavy", "light"))
            self.assertIn(x["imported"], ("journal.tsv", "events.tsv"))
            self.assertNotIn("\t", x["cmd"])
            self.assertLessEqual(len(x["cmd"]), 200)
        instants = [parse(x["ts"]) for x in ev]
        self.assertEqual(instants, sorted(instants))
        ends = [x for x in ev if x["ev"] == "end"]
        self.assertEqual(len(ends), len(j))
        for x in ends:
            for k in ("rc", "run_s", "wait_s"):
                self.assertIsInstance(x[k], int, (k, x))
        self.assertEqual(sorted({x["rc"] for x in ends}), [0, 1])  # failures survive the conversion
        self.assertEqual(oct(os.stat(os.path.join(self.dir, "events.jsonl")).st_mode & 0o777), "0o600")

    def test_import_old_columns_by_schema_generation(self):
        self.load()
        self.cl("import-tsv")
        old = [x for x in self.ev("end") if x["cmd"] == "sleep 6"][0]  # 8 columns: no cores, no cpu
        self.assertEqual((old["rc"], old["run_s"], old["cores"], old["cpu_used"], old["mem_peak_mb"]),
                         (0, 6, None, None, None))
        mid = [x for x in self.ev("end") if x["cmd"].startswith("bash build/qa/android_local.sh")][0]  # 10 columns
        self.assertEqual((mid["cores"], mid["cpu_used"], mid["mem_peak_mb"]), (2, 0.7, None))
        new = [x for x in self.ev("end") if x["cmd"].startswith("bash tools/shots.sh") and x.get("mem_peak_mb")][0]
        self.assertEqual((new["cores"], new["mem_peak_mb"], new["rc"]), (2, 2138, 1))  # 11 columns
        dash = [x for x in self.ev("end") if x["kind"] == "heavy" and x["cmd"] == "sh -c echo hi"][0]
        self.assertIsNone(dash["mem_peak_mb"])  # "-" is no measurement, not 0

    def test_import_keeps_queue_events_with_their_old_text(self):
        self.load()
        self.cl("import-tsv")
        nested = self.ev("nested")
        self.assertEqual(len(nested), 1)
        self.assertEqual(nested[0]["id"], "1920")
        q = self.ev("queued")[0]
        self.assertEqual((q["id"], q["kind"], q["cores"]), ("56490", "heavy", 1))
        self.assertIn("мест/ядер=16", q["detail"])

    def test_log_after_import(self):
        self.load()
        self.cl("import-tsv")
        r = self.cl("log", "-n", "5", env={"LC_ALL": "C"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 5)
        r = self.cl("log", "-n", "4", "--json")
        rows = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertEqual(rows, self.events()[-4:])
        every = self.cl("log", "-n", "1000").stdout.splitlines()
        self.assertEqual(len(every), len(self.events()))
        self.assertTrue(every[0].startswith("2026-12-10T18:26:13"))

    def test_new_runs_append_after_the_import_and_status_cores_reads_both(self):
        self.load()
        self.cl("import-tsv")
        n = len(self.events())
        self.cl("run", "--cores", "1", "--", "true")
        self.assertEqual(len(self.events()), n + 3)
        out = self.cl("status", "--cores").stdout
        self.assertIn("bash tools/shots.sh", out)
        self.assertEqual(self.cl("import-tsv").returncode, 125)  # does not overwrite or duplicate

    def test_import_with_only_one_of_the_files_or_none(self):
        os.makedirs(self.dir)
        shutil.copy(os.path.join(HERE, "fixtures", "events.tsv"), self.dir)
        self.assertEqual(self.cl("import-tsv").returncode, 0)
        shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        r = self.cl("import-tsv")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "imported 0 events"))

    def test_import_survives_garbage_lines(self):
        os.makedirs(self.dir)
        self.put(os.path.join(self.dir, "journal.tsv"),
                 "2026-12-10 18:26:13\tlight-1\t0\t0\t0\t-\tp/q\ttrue\n\xff\xfe not a row\n")
        r = self.cl("import-tsv")
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn(r.returncode, (0, 125))

    def test_log_on_a_fresh_folder_is_empty_not_an_error(self):
        r = self.cl("log")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_log_skips_a_torn_line(self):
        self.cl("light", "--", "true")
        with open(os.path.join(self.dir, "events.jsonl"), "a") as f:
            f.write('{"v":1,"ts":"2026-12-12T00:00:00+00:00","ev":"sta')  # a half-written last line
        r = self.cl("log", "-n", "50")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 3)

    def test_log_reads_rotated_files_in_order(self):
        self.write_config(log_max=1000, log_keep=2)
        for _ in range(8):
            self.cl("light", "--", "true")
        self.assertIn("events.jsonl.1", os.listdir(self.dir))
        ids = [json.loads(l)["ts"] for l in self.cl("log", "-n", "500", "--json").stdout.splitlines()]
        self.assertEqual(ids, sorted(ids))
        self.assertGreater(len(ids), len(self.events()) - 1)


if __name__ == "__main__":
    unittest.main()
