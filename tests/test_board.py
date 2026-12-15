"""Tests of the dashboard (corelocks/board.py and board.html): data from the state folder, live state, HTTP, the page.
Everything runs against a temporary state folder; nothing outside it is read or changed."""
import datetime
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from base import BIN, ROOT, Base  # noqa: E402
from corelocks import board, cli, metrics, procs  # noqa: E402
from corelocks.config import Config  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FMT = "%Y-%m-%d %H:%M:%S"
CYR = re.compile("[\u0400-\u04ff]")


def stamp(t):
    return datetime.datetime.fromtimestamp(t).strftime(FMT)


def jline(age_h, *rest):
    """A line of the old tsv files: local time, then the fields."""
    return stamp(time.time() - age_h * 3600) + "\t" + "\t".join(rest) + "\n"


def jl(age_h, ev, tz=None, **kw):
    """A line of events.jsonl with a time zone offset (UTC unless `tz`)."""
    t = datetime.datetime.now(tz or datetime.timezone.utc) - datetime.timedelta(hours=age_h)
    d = dict(v=1, ts=t.isoformat(timespec="milliseconds"), ev=ev)
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n"


def jend(age_h, i="100", **kw):
    base = dict(id=i, kind="heavy", cores=2, cwd="a/b", cmd="cmd", rc=0, run_s=5, wait_s=0, cpu_used=1.5, mem_peak_mb=900)
    base.update(kw)
    return jl(age_h, "end", **base)


class BoardBase(Base):
    pool = 16

    def setUp(self):
        super().setUp()
        for sub in ("now", "wait"):
            os.makedirs(os.path.join(self.dir, sub))
        self.free = 80
        p = mock.patch.object(procs, "free_pct", lambda: self.free)
        p.start()
        self.addCleanup(p.stop)
        board._cache.clear()
        board._jcache.clear()
        board._acache.clear()
        board._colors.clear()

    def cfg(self):
        return Config(os.path.join(self.tmp, "config.ini"))

    def w(self, name, text, mode="w"):
        with open(os.path.join(self.dir, name), mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
            f.write(text)

    def hist(self, hours):
        return board.history(self.cfg(), self.dir, hours)

    def state(self):
        board._cache.clear()
        return board._state(self.cfg(), self.dir)

    def live_pid(self):
        p = subprocess.Popen(["sleep", "60"])
        self.procs.append(p)
        return p.pid

    def dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def now_rec(self, name, pid, cores, cmd="bash tools/verify_all.sh", start=None):
        """A bash-era record of now/: its field 5 is the pid of the command."""
        self.w("now/" + name, "%d\t%d\tx/y\t2\t%d\t%s\t%s\n" % (pid, start or time.time() - 10, pid, cmd, cores))


class Journal(BoardBase):
    def test_old_and_new_rows(self):
        self.w("journal.tsv", "".join([
            jline(1, "heavy-1", "0", "5", "0", "2", "a/b", "cmd8"),                              # 8 fields
            jline(1, "heavy-2", "0", "5", "0", "2", "a/b", "cmd10", "2", "1.5"),                 # 10
            jline(1, "heavy-3", "1", "6", "124", "2", "a/b", "cmd11", "3", "2.25", "900"),       # 11
            jline(30, "heavy-4", "0", "5", "0", "2", "a/b", "old"),                              # outside the window
        ]))
        rows = self.hist(3)["journal"]
        self.assertEqual([r[7] for r in rows], ["cmd8", "cmd10", "cmd11"])
        self.assertTrue(all(len(r) == 12 for r in rows))
        self.assertIsNone(rows[0][8])
        self.assertIsNone(rows[1][10])
        self.assertEqual(rows[1][9], 1.5)
        self.assertEqual((rows[2][4], rows[2][8], rows[2][10]), (124, 3, 900))
        self.assertEqual(len(self.hist(48)["journal"]), 4)

    def test_broken_utf8_and_garbage(self):
        good = jline(1, "heavy-1", "0", "5", "0", "2", "a/b", "ok").encode()
        bad = stamp(time.time() - 3600).encode() + b"\theavy-2\t0\t5\t0\t2\ta/b\tcmd \xff\xfe\n"
        self.w("journal.tsv", b"\xff\xfe junk\n" + good + bad + "\n\nnot a time\tx\n".encode(), "wb")
        self.assertGreaterEqual(len(self.hist(3)["journal"]), 2)
        self.w("events.jsonl", "{broken\n" + jend(1) + "\xff junk\n", "w")
        board._jcache.clear()
        self.assertEqual(len(self.hist(3)["journal"]), 3)

    def test_missing_files(self):
        h = self.hist(3)
        self.assertEqual((h["journal"], h["events"]), ([], []))

    def test_big_journal(self):
        old = stamp(time.time() - 100 * 3600) + "\theavy-1\t0\t5\t0\t2\ta/b\told cmd\n"
        with open(os.path.join(self.dir, "journal.tsv"), "w", encoding="utf-8") as f:
            f.write(old * 40000)   # about 2.5 MB of old lines
            f.write(jline(0.5, "heavy-9", "0", "5", "0", "2", "a/b", "fresh"))
        t = time.time()
        rows = self.hist(3)["journal"]
        self.assertEqual([r[7] for r in rows], ["fresh"])
        self.assertLess(time.time() - t, 3)
        self.assertEqual(len(self.hist(168)["journal"]), 40001)

    def test_history_across_rotation(self):
        """The journal was rotated to journal.tsv.1: 24 h of history is complete, in time order; medians and cores_since too."""
        row = lambda age, i, run: jline(age, "heavy-%d" % i, "0", str(run), "0", "2", "a/b", "same cmd", "2", "1.5", "100")
        self.w("journal.tsv.1", "".join(row(20 - i, i, 10 * (i + 1)) for i in range(3)))   # 20, 19, 18 h ago
        self.w("journal.tsv", "".join(row(2 - i * 0.5, 3 + i, 40) for i in range(3)))       # recent
        self.w("events.tsv.1", jline(5, "end", "1", "heavy", "2", "a/b", "cmd", "x"))
        self.w("events.tsv", jline(1, "end", "2", "heavy", "2", "a/b", "cmd", "x"))
        h = self.hist(24)
        self.assertEqual(len(h["journal"]), 6)
        self.assertEqual([r[0] for r in h["journal"]], sorted(r[0] for r in h["journal"]))
        self.assertEqual([e[2] for e in h["events"]], ["1", "2"])
        self.assertEqual(len(self.hist(3)["journal"]), 3)           # the window fits the main file: .1 is not needed
        self.assertEqual(board._medians(self.dir)["same cmd"], 30)  # 10,20,30,40,40,40 -> median
        self.assertLess(h["cores_since"], time.time() - 19 * 3600)  # the oldest row comes from .1

    def test_rotated_only(self):
        self.w("journal.tsv.1", jline(1, "heavy-1", "0", "5", "0", "2", "a/b", "only1"))
        self.assertEqual([r[7] for r in self.hist(3)["journal"]], ["only1"])   # right after a rotation there is no main file

    def test_events(self):
        ev = lambda age, kind, i: jline(age, kind, i, "heavy", "2", "a/b", "cmd", "x")
        self.w("events.tsv", ev(1, "queued", "1") + ev(1, "wait_mem", "1") + ev(1, "start", "1") + ev(1, "limit", "1")
               + ev(1, "end", "1") + ev(30, "end", "0"))
        self.assertEqual([e[1] for e in self.hist(3)["events"]], ["queued", "wait_mem", "start", "limit", "end"])

    def test_events_last_200(self):
        self.w("events.tsv", "".join(jline(1, "end", str(i), "heavy", "2", "a/b", "cmd", "x") for i in range(250)))
        evs = self.hist(3)["events"]
        self.assertEqual(len(evs), 200)
        self.assertEqual(evs[-1][2], "249")

    def test_median_by_normalized_command(self):
        self.w("journal.tsv", "".join(jline(1, "heavy-%d" % i, "0", str(t), "0", "2", "a/b", "BOT=0 bash tools/x.sh")
                                      for i, t in enumerate((10, 20, 30))))
        self.now_rec("heavy-1", self.live_pid(), 2, cmd="env FOO=1 bash tools/x.sh", start=time.time() - 500)
        self.assertEqual(self.state()["running"][0]["median"], 20)

    def test_median_for_same_command(self):
        self.w("journal.tsv", "".join(jline(1, "heavy-%d" % i, "0", str(s), "0", "2", "a/b", "same cmd")
                                      for i, s in enumerate((10, 20, 30))))
        self.now_rec("heavy-1", self.live_pid(), 2, cmd="same cmd", start=time.time() - 500)
        r = self.state()["running"][0]
        self.assertEqual(r["median"], 20)
        self.assertTrue(r["hint"])   # running longer than usual

    def test_short_light_rows_counted_not_sent(self):
        self.w("journal.tsv", jline(1, "light-1", "0", "1", "0", "-", "a/b", "godot --headless --import") * 3
               + jline(1, "light-1", "0", "9", "0", "-", "a/b", "godot --headless --import"))
        h = self.hist(3)
        self.assertEqual(len(h["journal"]), 1)
        self.assertEqual(h["short_light"], {"godot --headless --import": 3})

    def test_cores_since(self):
        self.assertIsNone(self.hist(3)["cores_since"])
        self.w("journal.tsv", jline(2, "heavy-1", "0", "100", "0", "2", "a/b", "cmd", "2", "1.5", "900")
               + jline(1, "heavy-2", "0", "50", "0", "2", "a/b", "cmd"))   # the second row is old format: no cores
        self.assertAlmostEqual(self.hist(3)["cores_since"], time.time() - 2 * 3600 - 100, delta=5)


class JsonlSources(BoardBase):
    def test_window_by_ts_with_offset(self):
        minus5 = datetime.timezone(datetime.timedelta(hours=-5))
        plus2 = datetime.timezone(datetime.timedelta(hours=2))
        self.w("events.jsonl", jend(30, "1", cmd="old") + jend(2, "2", tz=minus5, cmd="in-minus5")
               + jend(1, "3", tz=plus2, cmd="in-plus2"))
        self.assertEqual([r[7] for r in self.hist(3)["journal"]], ["in-minus5", "in-plus2"])
        self.assertEqual(len(self.hist(48)["journal"]), 3)
        self.assertAlmostEqual(self.hist(3)["journal"][0][0], time.time() - 2 * 3600, delta=5)

    def test_several_rotations(self):
        self.w("events.jsonl.2", jend(40, "1", cmd="r2") + jend(30, "2", cmd="r2b"))
        self.w("events.jsonl.1", jend(20, "3", cmd="r1") + jend(10, "4", cmd="r1b"))
        self.w("events.jsonl", jend(2, "5", cmd="live"))
        self.assertEqual([r[7] for r in self.hist(168)["journal"]], ["r2", "r2b", "r1", "r1b", "live"])
        self.assertEqual([r[7] for r in self.hist(12)["journal"]], ["r1b", "live"])
        self.assertEqual([r[7] for r in self.hist(25)["journal"]], ["r1", "r1b", "live"])
        self.assertEqual([e[2] for e in self.hist(25)["events"]], ["3", "4", "5"])

    def test_old_tsv_and_imported_jsonl_not_counted_twice(self):
        self.w("journal.tsv", jline(1, "heavy-1", "0", "5", "0", "2", "a/b", "A", "2", "1.5", "100")
               + jline(1, "heavy-2", "0", "6", "0", "2", "a/b", "B", "2", "1.5", "100"))
        self.w("events.tsv", jline(1, "queued", "1", "heavy", "2", "a/b", "A", "x"))
        self.w("events.jsonl", jend(1, "1", cmd="A", imported="journal.tsv") + jend(1, "2", cmd="B", imported="journal.tsv")
               + jl(1, "queued", id="1", kind="heavy", cores=2, cwd="a/b", cmd="A", detail="x", imported="events.tsv")
               + jend(0.5, "3", cmd="native"))
        h = self.hist(3)
        self.assertEqual(sorted(r[7] for r in h["journal"]), ["A", "B", "native"])
        self.assertEqual(sorted(e[1] for e in h["events"]), ["end", "queued"])
        os.unlink(os.path.join(self.dir, "journal.tsv"))   # once the old files are gone, the imported lines count
        os.unlink(os.path.join(self.dir, "events.tsv"))
        board._jcache.clear()
        h = self.hist(3)
        self.assertEqual(sorted(r[7] for r in h["journal"]), ["A", "B", "native"])
        self.assertEqual(sorted(e[1] for e in h["events"]), ["end", "end", "end", "queued"])

    def shifted(self, name):
        """A real-format fixture with its times moved so that the newest line is a minute old."""
        with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as f:
            lines = [ln.rstrip("\n") for ln in f if ln.strip()]
        ts = [datetime.datetime.strptime(ln[:19], FMT) for ln in lines]
        delta = datetime.datetime.now() - max(ts) - datetime.timedelta(minutes=1)
        return lines, "".join((t + delta).strftime(FMT) + ln[19:] + "\n" for t, ln in zip(ts, lines))

    def test_fixtures_are_read(self):
        jlines, jtext = self.shifted("journal.tsv")
        elines, etext = self.shifted("events.tsv")
        self.w("journal.tsv", jtext)
        self.w("events.tsv", etext)
        h = self.hist(168)
        self.assertEqual(len(h["journal"]) + sum(h["short_light"].values()), len(jlines))
        self.assertEqual(len(h["events"]), len(elines))
        end = [e for e in h["events"] if e[1] == "end"][0]
        self.assertEqual((end[7]["code"], end[7]["ran"], end[7]["taken"], end[7]["peak"]), (0, 0, 0.0, None))
        self.assertTrue(all(isinstance(e[7], dict) for e in h["events"]))

    def test_end_becomes_journal_row(self):
        self.w("events.jsonl", jend(1, "100", wait_s=3, run_s=52, rc=1, cpu_used=1.25, mem_peak_mb=640)
               + jend(1, "7", kind="light", cores=None, run_s=9, cpu_used=None, mem_peak_mb=None))
        r = self.hist(3)["journal"]
        self.assertEqual([x[1:] for x in r], [["heavy-100", 3, 52, 1, "", "a/b", "cmd", 2, 1.25, 640, None],
                                              ["light-7", 0, 9, 0, "", "a/b", "cmd", None, None, None, None]])

    def test_detail_is_an_object(self):
        self.w("events.jsonl", jend(1, "1", wait_s=3, run_s=52, rc=1, cpu_used=1.25, mem_peak_mb=640)
               + jl(1, "wait_mem", id="2", kind="heavy", cores=2, cwd="a/b", cmd="c", free_pct=22)
               + jl(1, "limit", id="3", kind="heavy", cores=2, cwd="a/b", cmd="c", limit_s=600, mem_peak_mb=1306)
               + jl(1, "oom", id="4", kind="heavy", cores=2, cwd="a/b", cmd="c", mem_mb=2000, mem_max_mb=1500)
               + jl(1, "cancel", id="5", kind="heavy", cores=2, cwd="a/b", cmd="c", signal=2))
        by = {e[1]: e[7] for e in self.hist(3)["events"]}
        none = dict(code=None, ran=None, waited=None, taken=None, peak=None, free=None, limit=None)
        self.assertEqual(by["end"], dict(none, code=1, ran=52, waited=3, taken=1.25, peak=640))
        self.assertEqual(by["wait_mem"], dict(none, free=22))
        self.assertEqual(by["limit"], dict(none, limit=600, peak=1306))
        self.assertEqual(by["oom"], dict(none, peak=2000))
        self.assertEqual(by["cancel"], none)

    def test_legacy_detail_text(self):
        d = board._legacy_detail("код 0, шла 52 с, ждала 3 с, ядер взято 1.5, пик памяти 880 МБ, свободно 22 %")
        self.assertEqual(d, dict(code=0, ran=52, waited=3, taken=1.5, peak=880, free=22, limit=None))
        self.assertEqual(board._legacy_detail("лимит 600, пик памяти 1306 МБ")["limit"], 600)
        self.assertEqual(board._legacy_detail("место heavy-18152, ждала 12 с, JOBS=2, pid 18212")["waited"], 12)
        self.assertEqual(set(board._legacy_detail("")), {"code", "ran", "waited", "taken", "peak", "free", "limit"})
        self.assertTrue(all(v is None for v in board._legacy_detail("garbage").values()))


class State(BoardBase):
    def test_running_alive_and_stale(self):
        self.now_rec("heavy-1", self.live_pid(), 3)
        self.now_rec("heavy-2", self.dead_pid(), 4)
        s = self.state()
        by = {r["slot"]: r for r in s["running"]}
        self.assertFalse(by["heavy-1"]["stale"])
        self.assertTrue(by["heavy-2"]["stale"])
        self.assertEqual(by["heavy-1"]["ordered"], 3)
        self.assertEqual(by["heavy-1"]["kind"], "heavy")
        self.assertGreaterEqual(by["heavy-1"]["elapsed"], 10)
        self.assertEqual(s["pool"], 16)
        self.assertEqual(s["used_cores"], 3)   # a dead record takes no cores
        for k in ("waiting", "free_mem_pct", "load", "ncpu", "now", "bg_procs", "bg_name", "reserve", "host", "light_slots"):
            self.assertIn(k, s)
        self.assertGreaterEqual(s["taken_total"], 0)
        self.assertEqual(s["reserve"], max(0, procs.ncpu() - 16))
        self.assertTrue(all(r["color"] in range(6) for r in s["running"] if not r["stale"]))

    def test_cores_since_in_api(self):
        self.w("journal.tsv", jline(5, "heavy-1", "0", "100", "0", "2", "a/b", "cmd", "2", "1.5", "900"))
        self.assertAlmostEqual(self.hist(3)["cores_since"], time.time() - 5 * 3600 - 100, delta=5)

    def test_waited_from_fractional_since(self):  # the Python core writes the enqueue time as %.3f
        w = self.live_pid()
        self.w("wait/%d" % w, "%.3f\tx/y\tcmd\t2\tL\n" % (time.time() - 30))
        self.assertGreaterEqual({x["pid"]: x for x in self.state()["waiting"]}[w]["waited"], 30)

    def test_waiting_reasons_cores(self):
        w, d = self.live_pid(), self.dead_pid()
        self.now_rec("heavy-1", self.live_pid(), 6)
        self.now_rec("heavy-2", self.live_pid(), 6)
        self.w("wait/%d" % w, "%d\tx/y\tbash tools/shots.sh\t6\n" % (time.time() - 30))
        self.w("wait/%d" % d, "%d\tx/y\tbash dead\t2\n" % (time.time() - 30))
        by = {x["pid"]: x for x in self.state()["waiting"]}
        self.assertEqual(by[w]["cores"], 6)
        self.assertGreaterEqual(by[w]["waited"], 30)
        self.assertEqual(by[w]["reason"], "cores")   # asks 6, 4 free
        self.assertEqual(by[w]["free_cores"], 4)
        self.assertEqual(by[d]["reason"], "stale")

    def test_waiting_reason_mem_and_not_sticky(self):
        self.write_config(heavy_min_free_pct=30, light_min_free_pct=15)
        self.now_rec("heavy-1", self.live_pid(), 6)
        self.now_rec("heavy-2", self.live_pid(), 6)
        w, lw = self.live_pid(), self.live_pid()
        self.w("wait/%d" % w, "%d\tx/y\tcmd\t6\n" % (time.time() - 30))
        self.w("wait/%d" % lw, "%d\tx/y\tcmd\t-\n" % (time.time() - 30))
        self.free = 10
        by = {x["pid"]: x for x in self.state()["waiting"]}
        self.assertEqual((by[w]["reason"], by[lw]["reason"]), ("mem", "mem"))
        self.free = 20   # heavy still short of memory, light is not: no stuck "memory" reason
        by = {x["pid"]: x for x in self.state()["waiting"]}
        self.assertEqual((by[w]["reason"], by[lw]["reason"]), ("mem", "places"))
        self.free = 80
        by = {x["pid"]: x for x in self.state()["waiting"]}
        self.assertEqual((by[w]["reason"], by[lw]["reason"]), ("cores", "places"))

    def test_config_values_reach_state_and_reasons(self):
        self.write_config(pool=7, heavy_min_free_pct=44, light_min_free_pct=11, light_slots=3, fair_after=5)
        old, new = self.live_pid(), self.live_pid()
        self.w("wait/%d" % old, "%d\tx/y\tcmd\t2\n" % (time.time() - 60))
        self.w("wait/%d" % new, "%d\tx/y\tcmd\t2\n" % (time.time() - 10))
        s = self.state()
        self.assertEqual((s["pool"], s["heavy_min_free"], s["light_min_free"], s["light_slots"]), (7, 44, 11, 3))
        self.assertEqual(s["ncpu"], procs.ncpu())
        self.assertEqual(s["reserve"], max(0, procs.ncpu() - 7))
        by = {x["pid"]: x["reason"] for x in s["waiting"]}
        self.assertEqual((by[old], by[new]), ("turn", "senior"))   # fair_after = 5 s: the older one goes first
        self.free = 40   # below 44, above 11
        by = {x["pid"]: x["reason"] for x in self.state()["waiting"]}
        self.assertEqual((by[old], by[new]), ("mem", "mem"))

    def test_extra_process_gauge(self):
        procs_ = {11: (1, 5.0, 10.0, "/Apps/Foo.app/foo-bar --headless --path x"), 12: (1, 5.0, 10.0, "/Apps/Foo.app/foo-bar --path x"),
                  13: (1, 5.0, 10.0, "/Apps/Other --headless")}
        with mock.patch.object(board, "_ps", lambda: procs_):
            s = self.state()
            self.assertEqual((s["bg_procs"], s["bg_name"]), (0, ""))   # empty pattern: the gauge is off
            self.write_config(extra_process_pattern=r"^[^ ]*foo[^ ]* .*--headless")
            s = self.state()
            self.assertEqual((s["bg_procs"], s["bg_name"]), (1, r"^[^ ]*foo[^ ]* .*--headless"))   # case-insensitive
            self.write_config(extra_process_label="Foo")
            self.assertEqual(self.state()["bg_name"], "Foo")
            self.write_config(extra_process_pattern="([unclosed")
            self.assertEqual(self.state()["bg_procs"], 0)   # a bad pattern must not break the page

    def test_status_fields_from_server(self):
        # the page computes its status itself: the server must give the pool, cores, CPU, "taken" and each job's order
        self.write_config(pool=2)
        pid = self.live_pid()
        self.w("now/heavy-1", "%d\t%d\tx/y\t2\t%d\tbash tools/verify_all.sh\t2\n" % (os.getpid(), time.time() - 5, pid))
        with mock.patch.object(board, "_ps", lambda: {pid: (1, 390.0, 100.0, "verify")}):
            s = self.state()
        self.assertEqual((s["pool"], s["ncpu"], s["used_cores"]), (2, procs.ncpu(), 2))
        self.assertAlmostEqual(s["cpu_busy"], 3.9)
        self.assertAlmostEqual(s["taken_total"], 3.9)
        self.assertGreater(s["taken_total"], s["pool"])   # over: more taken than the pool
        r = s["running"][0]
        self.assertEqual(r["ordered"], 2)
        self.assertAlmostEqual(r["taken"], 3.9)

    def test_cpu_with_decimal_comma_locale(self):
        old = os.environ.get("LC_ALL")
        os.environ["LC_ALL"] = "ru_RU.UTF-8"
        p = subprocess.Popen([sys.executable, "-c", "while True: pass"])
        self.procs.append(p)
        try:
            time.sleep(1.5)
            self.w("now/heavy-1", "%d\t%d\tx/y\t1\t%d\tcmd\t1\n" % (os.getpid(), time.time() - 5, p.pid))
            self.assertGreater(self.state()["running"][0]["cpu"], 0)
        finally:
            if old is None:
                os.environ.pop("LC_ALL")
            else:
                os.environ["LC_ALL"] = old

    def test_read_only(self):
        missing = os.path.join(self.tmp, "nowhere")
        cfg = self.cfg()
        board._state(cfg, missing)
        board.history(cfg, missing, 3)
        self.assertFalse(os.path.exists(missing))

        def snap():
            out = {}
            for root, dirs, files in os.walk(self.dir):
                for n in dirs + files:
                    p = os.path.join(root, n)
                    st = os.stat(p)
                    out[p] = (st.st_mtime_ns, st.st_size, st.st_mode)
            return out
        self.now_rec("heavy-1", self.live_pid(), 2)
        self.w("wait/%d" % self.live_pid(), "%d\tx/y\tcmd\t2\n" % time.time())
        self.w("events.jsonl", jend(1))
        self.w("journal.tsv", jline(1, "heavy-1", "0", "5", "0", "2", "a/b", "c"))
        before = snap()
        self.state()
        self.hist(3)
        self.assertEqual(snap(), before)
        for n in (".pool.lock", ".last-start", ".log.lock"):
            self.assertFalse(os.path.exists(os.path.join(self.dir, n)))

    def test_missing_state_dirs_give_empty_lists(self):
        shutil.rmtree(os.path.join(self.dir, "now"))
        shutil.rmtree(os.path.join(self.dir, "wait"))
        s = self.state()
        self.assertEqual((s["running"], s["waiting"], s["used_cores"]), ([], [], 0))

    def test_real_job_is_seen_alive_then_gone(self):
        p = self.bg("run", "--cores", "2", "--", "sleep", "30")
        r = self.wait_for(lambda: [x for x in self.state()["running"] if not x["stale"]])[0]
        self.assertEqual((r["kind"], r["ordered"]), ("heavy", 2))
        self.assertIn("sleep 30", r["cmd"])
        self.assertEqual(self.state()["used_cores"], 2)
        p.terminate()   # SIGTERM: the runner stops its command and leaves
        p.wait(timeout=30)
        self.assertEqual([x for x in self.state()["running"] if not x["stale"]], [])
        self.assertEqual(self.state()["used_cores"], 0)


class Http(BoardBase):
    @classmethod
    def setUpClass(cls):
        cls.srv = board.make_server(None, "", "127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        super().setUp()
        self.srv.cfg, self.srv.state_dir, self.srv.allow_hosts = self.cfg(), self.dir, []

    def req(self, path, method="GET", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=b"x" if method == "POST" else None, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def test_routes(self):
        r, b = self.req("/")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader("Content-Type").startswith("text/html"))
        self.assertIn(b"parseEv", b)
        self.assertFalse(re.search(rb"https?://", b.replace(b"http://www.w3.org/2000/svg", b"")), "external address on the page")
        r, b = self.req("/api/state")
        self.assertEqual(r.status, 200)
        self.assertIn("running", json.loads(b))
        r, b = self.req("/api/history?hours=3")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(b)["hours"], 3)
        self.assertEqual(self.req("/x")[0].status, 404)
        self.assertEqual(self.req("/api/nope")[0].status, 404)
        for p in ("/", "/api/state"):
            self.assertNotEqual(self.req(p, "POST")[0].status, 200)

    def test_gzip_history(self):
        self.w("journal.tsv", "".join(jline(0.1, "heavy-%d" % i, "0", "50", "0", "2", "a/b", "bash tools/verify_all.sh")
                                      for i in range(200)))
        r, b = self.req("/api/history?hours=3", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertEqual(len(json.loads(gzip.decompress(b))["journal"]), 200)
        r, b = self.req("/api/history?hours=3")   # without the header: plain
        self.assertIsNone(r.getheader("Content-Encoding"))
        json.loads(b)

    def test_host_check_default(self):
        for host, code in (("evil.com", 403), ("127.0.0.1", 200), ("localhost:3004", 200), ("LOCALHOST", 200),
                           ("[::1]:3004", 200), ("mac.tail1.ts.net", 403), ("", 403)):
            r, _ = self.req("/api/state", headers={"Host": host})
            self.assertEqual(r.status, code, host)
            if code == 403:
                self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy") or "")

    def test_allow_host_glob(self):
        self.srv.allow_hosts = ["*.example.net"]
        for host, code in (("a.example.net", 200), ("A.Example.NET:3004", 200), ("evil.com", 403),
                           ("a.example.net.evil.com", 403), ("example.net", 403), ("localhost:%d" % self.port, 200)):
            r, _ = self.req("/api/state", headers={"Host": host})
            self.assertEqual(r.status, code, host)

    def test_host_ok_uses_the_bound_host(self):
        srv = lambda host: SimpleNamespace(host=host, allow_hosts=[])
        self.assertTrue(board.host_ok(srv("mybox.lan"), "mybox.lan:3004"))
        self.assertFalse(board.host_ok(srv("0.0.0.0"), "0.0.0.0"))   # a wildcard bind allows no extra name
        self.assertFalse(board.host_ok(srv("::"), "[::]:3004"))
        self.assertTrue(board.host_ok(srv("0.0.0.0"), "127.0.0.1"))

    def test_post_has_security_headers(self):
        r, _ = self.req("/", "POST")
        self.assertEqual(r.status, 501)
        self.assertIn("no-store", r.getheader("Cache-Control"))
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy") or "")

    def test_headers(self):
        for p in ("/", "/api/state", "/api/history", "/x"):
            r, _ = self.req(p)
            self.assertIn("no-store", r.getheader("Cache-Control"), p)
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff", p)
            self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy") or "", p)

    def test_not_found_is_english(self):
        self.assertEqual(self.req("/x")[1], b"not found\n")

    def test_hours_clamp(self):
        h = lambda q: json.loads(self.req("/api/history" + q)[1])["hours"]
        self.assertEqual(h(""), 24)
        self.assertEqual(h("?hours=abc"), 24)
        self.assertEqual(h("?hours=9999"), 168)
        self.assertEqual(h("?hours=-5"), 1)
        self.assertEqual(h("?hours=0"), 1)
        self.assertEqual(h("?hours=168"), 168)

    def test_default_host_is_loopback(self):
        a = cli.build().parse_args(["board"])
        self.assertEqual((a.host, a.port, a.allow_host), ("127.0.0.1", 3004, []))
        a = cli.build().parse_args(["board", "--allow-host", "*.a.net", "--allow-host", "b.net", "--port", "0"])
        self.assertEqual((a.allow_host, a.port), (["*.a.net", "b.net"], 0))


class CliSmoke(BoardBase):
    def start(self, *args):
        p = subprocess.Popen([sys.executable, BIN, "board", "--port"] + list(args), env=self.env(), cwd=self.tmp,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.stderr.close)
        return p

    def test_serves_and_stops(self):
        p = self.start("0")
        line = p.stdout.readline()
        m = re.match(r"corelocks board: http://127\.0\.0\.1:(\d+)/ \(read-only, state (.+)\)$", line.strip())
        self.assertTrue(m, line)
        port = int(m.group(1))
        self.assertEqual(m.group(2), self.dir)
        for path, code in (("/", 200), ("/api/state", 200), ("/api/history", 200), ("/other", 404)):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", path)
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual(r.status, code, path)
        p.terminate()   # by PID: only our own process
        p.wait(timeout=15)

    def test_busy_port_is_125(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        try:
            p = self.start(str(s.getsockname()[1]))
            self.assertEqual(p.wait(timeout=15), 125)
            self.assertIn("corelocks:", p.stderr.read())
        finally:
            s.close()

    def test_does_not_create_the_state_folder(self):
        shutil.rmtree(self.dir)
        p = self.start("0")
        p.stdout.readline()
        p.terminate()
        p.wait(timeout=15)
        self.assertFalse(os.path.exists(self.dir))


class Routes(BoardBase):
    """/api/runs, /api/runs.csv, /api/rollup, /api/metrics and the collector round."""

    def setUp(self):
        super().setUp()
        lines = [jend(30, "1", cmd="bash tools/verify_all.sh", cwd="w/alpha", run_s=100, cores=2, cpu_used=1.0),
                 jend(20, "2", cmd="bash tools/verify_all.sh", cwd="w/beta", rc=1, run_s=10, cores=2, cpu_used=0.5),
                 jend(10, "3", kind="light", cmd="godot --headless x", cwd="w/alpha", rc=124, run_s=600, cores=None, cpu_used=None),
                 jend(5, "4", cmd="=cmd(\"x\"),y", cwd="w/gamma", run_s=3)]
        self.w("events.jsonl", "".join(lines))
        self.srv = board.make_server(self.cfg(), self.dir, "127.0.0.1", 0, metrics_dir=os.path.join(self.tmp, "m"))
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        b = r.read()
        c.close()
        return r, b

    def api(self, path):
        r, b = self.get(path)
        self.assertEqual(r.status, 200, b)
        return json.loads(b)

    def test_runs_whole_journal_and_filters(self):
        d = self.api("/api/runs")
        self.assertEqual((d["total"], d["page"], d["pages"]), (4, 1, 1))
        self.assertEqual([r[1] for r in d["rows"]], ["heavy-4", "light-3", "heavy-2", "heavy-1"])   # newest first
        self.assertEqual(d["cols"][:4], ["t", "id", "kind", "cmd"])
        self.assertEqual(self.api("/api/runs?rc=fail")["total"], 1)
        self.assertEqual(self.api("/api/runs?rc=limit")["total"], 1)
        self.assertEqual(self.api("/api/runs?rc=ok")["total"], 2)
        self.assertEqual(self.api("/api/runs?kind=light")["total"], 1)
        self.assertEqual(self.api("/api/runs?q=VERIFY")["total"], 2)         # case-insensitive, command
        self.assertEqual(self.api("/api/runs?q=alpha")["total"], 2)          # and folder
        self.assertEqual(self.api("/api/runs?dir=beta")["total"], 1)
        self.assertEqual(self.api("/api/runs?cmd=tools/verify_all.sh")["total"], 2)
        self.assertEqual(self.api("/api/runs?min_s=50")["total"], 2)
        self.assertEqual(self.api("/api/runs?to=%d" % (time.time() - 8 * 3600))["total"], 3)
        self.assertIn("tools/verify_all.sh", self.api("/api/runs")["cmds"])

    def test_runs_sort_and_pages(self):
        d = self.api("/api/runs?sort=-ran&per=2")
        self.assertEqual((d["pages"], [r[6] for r in d["rows"]]), (2, [600, 100]))
        d = self.api("/api/runs?sort=ran&per=2&page=2")
        self.assertEqual([r[6] for r in d["rows"]], [100, 600])
        self.assertEqual(self.api("/api/runs?per=2&page=99")["page"], 2)       # clamped
        self.assertEqual(self.api("/api/runs?sort=-ordered")["rows"][-1][8], None)   # empty values go last

    def test_bad_queries_are_400(self):
        for q in ("rc=boom", "kind=x", "sort=nope", "from=abc", "per=x"):
            self.assertEqual(self.get("/api/runs?" + q)[0].status, 400, q)
        self.assertEqual(self.get("/api/metrics?from=10&to=5")[0].status, 400)
        self.assertEqual(self.get("/api/rollup?by=week")[0].status, 400)

    def test_csv(self):
        r, b = self.get("/api/runs.csv?sort=end")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader("Content-Type").startswith("text/csv"))
        self.assertIn("attachment", r.getheader("Content-Disposition"))
        lines = b.decode().splitlines()
        self.assertEqual(lines[0], ",".join(board.RUN_COLS))
        self.assertEqual(len(lines), 5)
        self.assertIn("'=cmd(\"\"x\"\"),y", lines[-1])          # a formula is not run by a spreadsheet; quotes doubled
        self.assertEqual(len(self.get("/api/runs.csv?rc=fail")[1].decode().splitlines()), 2)

    def test_rollup_and_metrics_shapes(self):
        d = self.api("/api/rollup?by=hour&from=%d&to=%d" % (time.time() - 40 * 3600, time.time()))
        self.assertEqual(d["by"], "hour")
        self.assertEqual(sum(r["runs"] for r in d["rows"]), 4)
        self.assertEqual(sum(r["fail"] for r in d["rows"]), 1)
        self.assertEqual(sum(r["lim"] for r in d["rows"]), 1)
        self.assertIn("h tools/verify_all.sh", {k for r in d["rows"] for k in r["cmds"]})
        day = self.api("/api/rollup?by=day&from=%d" % (time.time() - 40 * 3600))
        self.assertEqual(sum(r["runs"] for r in day["rows"]), 4)
        m = self.api("/api/metrics")
        self.assertEqual(set(m), {"t0", "step", "n", "cols"})
        self.assertEqual(m["cols"], {})                          # nothing collected: empty, not an error
        self.assertFalse(os.path.exists(os.path.join(self.dir, "metrics")))   # --metrics-dir was used
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "m")))         # and reading creates nothing

    def test_metrics_dir_default_and_env(self):
        srv = SimpleNamespace(metrics_dir=None, state_dir="/x/state")
        self.assertEqual(board._store(srv).dir, "/x/state/metrics")
        with mock.patch.dict(os.environ, {"CORELOCKS_METRICS_DIR": "/y/m"}):
            self.assertEqual(board._store(srv).dir, "/y/m")
        self.assertEqual(board._store(SimpleNamespace(metrics_dir="/z", state_dir="/x")).dir, "/z")

    def test_snapshot_counts_ordered_and_accounted(self):
        self.now_rec("heavy-1", self.live_pid(), 3)
        got = {}

        class Fake:
            def sample(self, table, kids, roots, **kw):
                got["roots"] = roots
                return {"t": 1.0}
        with mock.patch.object(board, "state", lambda c, d: {"running": [{"kind": "heavy", "stale": False, "ordered": 3}]}):
            r = board._snapshot(self.cfg(), self.dir, Fake())
        self.assertEqual((r["od"], r["ac"]), (3, None))          # a queue that does not report accounted cores
        self.assertEqual(len(got["roots"]), 1)
        run = [{"kind": "heavy", "stale": False, "ordered": 3, "accounted": 1.5}, {"kind": "light", "stale": False, "ordered": None}]
        with mock.patch.object(board, "state", lambda c, d: {"running": run}):
            self.assertEqual(board._snapshot(self.cfg(), self.dir, Fake())["ac"], 1.5)

    def test_collect_loop_writes_and_stops(self):
        stop = threading.Event()
        cfg = self.cfg()
        cfg.v["metrics_interval"] = 0.01
        md = os.path.join(self.tmp, "m2")
        t = threading.Thread(target=board.collect_loop, args=(cfg, self.dir, md, stop), daemon=True)
        t.start()
        end = time.time() + 10
        while time.time() < end and not (os.path.exists(os.path.join(md, "hour.jsonl")) and metrics_raw(md)):
            time.sleep(0.05)
        stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertTrue(metrics_raw(md))
        self.assertTrue(os.path.exists(os.path.join(md, "hour.jsonl")))

    def test_history_and_state_carry_the_command_key(self):
        h = self.api("/api/history?hours=48")
        self.assertEqual(h["keys"]["bash tools/verify_all.sh"], board.cmd_key("bash tools/verify_all.sh"))
        self.now_rec("heavy-5", self.live_pid(), 2, cmd="bash tools/verify_all.sh")
        board._cache.clear()
        self.assertEqual(self.api("/api/state")["running"][0]["key"], "tools/verify_all.sh")

    def test_cache_does_not_grow_without_bound(self):
        board._cache.clear()
        for i in range(board.CACHE_MAX * 3):
            board._cached(("k", i), 1000, lambda: i)
        self.assertLessEqual(len(board._cache), board.CACHE_MAX)
        board._cache[("old",)] = (time.time() - 5, 1)
        board._cached(("new",), 10, lambda: 2)
        self.assertNotIn(("old",), board._cache)       # expired entries go on the next store

    def test_odd_ranges(self):
        for q in ("from=nan", "from=-inf", "to=inf", "per=1e999"):
            self.assertEqual(self.get("/api/runs?" + q)[0].status, 400, q)
        for route in ("/api/metrics", "/api/rollup"):
            self.assertEqual(self.get(route + "?from=nan")[0].status, 400, route)
            r, b = self.get(route + "?from=0")             # capped to 3 years, answered small
            self.assertEqual(r.status, 200)
            self.assertLess(len(b), 2_000_000)
        self.assertEqual(self.api("/api/runs?per=1e9&page=1e30")["per"], 500)

    def test_csv_keeps_negative_numbers(self):
        self.w("events.jsonl", jend(1, "9", rc=-9))
        board._cache.clear()
        board._acache.clear()
        row = self.get("/api/runs.csv")[1].decode().splitlines()[1].split(",")
        self.assertEqual(row[5], "-9")

    def test_collect_loop_survives_a_failing_maintain(self):
        stop = threading.Event()
        cfg = self.cfg()
        cfg.v["metrics_interval"] = 0.01
        md = os.path.join(self.tmp, "m3")
        calls = []

        def boom(self_, *a, **k):
            calls.append(1)
            raise RuntimeError("x")
        with mock.patch.object(metrics.Store, "maintain", boom):
            t = threading.Thread(target=board.collect_loop, args=(cfg, self.dir, md, stop), daemon=True)
            t.start()
            end = time.time() + 10
            while time.time() < end and not metrics_raw(md):
                time.sleep(0.05)
            time.sleep(0.3)
            stop.set()
            t.join(5)
        self.assertTrue(metrics_raw(md))      # snapshots go on
        self.assertEqual(len(calls), 1)       # and the backfill is not retried every round

    def test_config_keys(self):
        c = self.cfg()
        self.assertEqual((c["metrics_interval"], c["metrics_keep_days"]), (10.0, 8))
        self.write_config(metrics_keep_days=0)
        with self.assertRaises(ValueError):
            self.cfg()


def metrics_raw(md):
    try:
        return any(n.startswith("raw-") for n in os.listdir(md))
    except OSError:
        return False


# ---------------------------------------------------------------- the page (parsed in node, when node exists)
NODE = shutil.which("node")
PAGE = board.page()
STUB = """
const mk=()=>({className:'',textContent:'',hidden:false,style:{setProperty(){},},dataset:{},lastChild:{textContent:''},
  classList:{toggle(){},add(){},remove(){}},setAttribute(){},addEventListener(){},append(){},replaceChildren(){},children:[],
  querySelectorAll:()=>[mk(),mk(),mk()],closest(){return null}});
const els={};
globalThis.document={getElementById:i=>els[i]||(els[i]=mk()),querySelectorAll:()=>[mk(),mk(),mk()],documentElement:mk(),addEventListener(){},
  createElement:mk,createElementNS:mk,toDateString(){return''}};
globalThis.localStorage={getItem:()=>'ru',setItem(){}};globalThis.addEventListener=()=>{};
globalThis.innerWidth=1000;globalThis.innerHeight=800;
"""


def page_script():
    m = re.search(r"<script>(.*)</script>", PAGE, re.S)
    # the last line starts polling: not wanted in a test
    return m.group(1).replace("tickState();tickHist();setInterval(tickState,2000);setInterval(tickHist,30000);", "")


def run_node(body):
    """Runs the page script with a stub DOM and returns the JSON the test body printed."""
    r = subprocess.run([NODE, "-e", STUB + page_script() + "\n;" + body], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr[-800:])
    return json.loads(r.stdout)


class Page(unittest.TestCase):
    def srv_state(self, **kw):
        base = dict(now=time.time(), ncpu=18, pool=16, cpu_busy=5, taken_total=3, running=[], waiting=[])
        base.update(kw)
        return base

    @unittest.skipUnless(NODE, "no node")
    def test_status_levels(self):
        cases = {
            "ok": self.srv_state(running=[{"hint": "", "stale": False}]),
            "cpu89": self.srv_state(cpu_busy=16.0),
            "cpu90": self.srv_state(cpu_busy=16.2),
            "cpu100": self.srv_state(cpu_busy=18.0),
            "over": self.srv_state(taken_total=3.9, pool=2),
            "notover": self.srv_state(taken_total=2.0, pool=2),
            "stuck": self.srv_state(running=[{"hint": "stuck", "stale": False}]),
        }
        out = run_node("const o={};for(const [k,s] of Object.entries(%s)){ST=s;offline=false;lastOk=Date.now();setLang('ru');renderStatus();"
                       "o[k]=[els.status.className,els.status.lastChild.textContent]}console.log(JSON.stringify(o))" % json.dumps(cases))
        self.assertEqual(out["ok"][0].strip(), "status")
        self.assertEqual(out["cpu89"][0].strip(), "status")      # 88.9 % is still green
        self.assertIn("warn", out["cpu90"][0])
        self.assertIn("bad", out["cpu100"][0])
        self.assertIn("warn", out["over"][0])
        self.assertIn("3,9", out["over"][1])                      # "taken 3,9 with a pool of 2"
        self.assertEqual(out["notover"][0].strip(), "status")
        self.assertIn("bad", out["stuck"][0])

    def test_pool_and_light_places_come_from_state(self):
        self.assertNotIn("up to 4", PAGE)
        self.assertIn("(ST&&ST.pool)||1", PAGE)

    def test_csp_and_no_external(self):
        csp = {k.split()[0]: " ".join(k.split()[1:]) for k in (x.strip() for x in board.CSP.split(";")) if k}
        self.assertEqual(csp["img-src"], "data:")
        self.assertEqual(csp["default-src"], "'none'")
        self.assertEqual(csp["connect-src"], "'self'")
        for k, v in csp.items():
            self.assertNotRegex(v, r"https?:|\*", k)
        self.assertNotRegex(board.CSP, r"https?:")
        # the favicon is data:, no external links on the page (except the SVG namespace)
        self.assertIn('rel="icon" href="data:', PAGE)
        self.assertNotRegex(PAGE.replace("http://www.w3.org/2000/svg", ""), r"https?://")

    def test_palette_not_status_colors(self):
        css = lambda n: re.search(r"--%s:(#[0-9a-fA-F]{6})" % n, PAGE).group(1)
        cs = [css("c%d" % i) for i in range(6)]
        self.assertEqual(len(re.findall(r"--c\d:#", PAGE)), len(cs))   # exactly 6 colors, NPAL matches
        self.assertIn("const NPAL=%d;" % len(cs), PAGE)
        self.assertEqual(PAGE.count("--c6:"), 0)
        status = [css(n) for n in ("ok", "warn", "bad")]

        def lab(h):
            c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            c = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in c]
            x, y, z = (sum(a * b for a, b in zip(row, c)) for row in
                       ((.4124, .3576, .1805), (.2126, .7152, .0722), (.0193, .1192, .9505)))
            f = lambda t: t ** (1 / 3) if t > .008856 else 7.787 * t + 16 / 116
            fx, fy, fz = f(x / .95047), f(y), f(z / 1.08883)
            return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)
        de = lambda a, b: sum((p - q) ** 2 for p, q in zip(lab(a), lab(b))) ** .5
        for c in cs:
            for s in status[1:]:     # yellow and red are status colors; the timeline must differ from them
                self.assertGreater(de(c, s), 15, (c, s))
        for a, b in zip(cs, cs[1:]):
            self.assertGreaterEqual(de(a, b), 10, (a, b))
        self.assertEqual(len(set(cs)), len(cs))

    @unittest.skipUnless(NODE, "no node")
    def test_dictionary_ru_en_same_keys(self):
        out = run_node("const k=o=>Object.keys(o).sort();const r={ru:k(T.ru),en:k(T.en),ruu:k(T.ru.u),enu:k(T.en.u),types:{}};"
                       "for(const l of ['ru','en'])for(const [a,v] of Object.entries(T[l]))r.types[l+'.'+a]=typeof v;console.log(JSON.stringify(r))")
        self.assertEqual(out["ru"], out["en"])
        self.assertEqual(out["ruu"], out["enu"])
        for key in out["ru"]:
            self.assertEqual(out["types"]["ru." + key], out["types"]["en." + key], key)   # string here, string there; function, function

    @unittest.skipUnless(NODE, "no node")
    def test_no_internal_words_in_dictionary(self):
        # call every string and function of the dictionary with samples: no internal words anywhere in the output
        out = run_node("const all=[];for(const l of ['ru','en'])for(const v of Object.values(T[l])){"
                       "if(typeof v==='string')all.push(v);else if(typeof v==='function'){for(const a of [[1],[2,3],[5,1,2,3],['x']])try{all.push(String(v(...a)))}catch(e){}}"
                       "else if(v&&typeof v==='object')all.push(...Object.values(v).map(String))}console.log(JSON.stringify(all))")
        text = "\n".join(out)
        for word in ("место heavy", "heavy-", "JOBS", "RESERVE", "Godot"):
            self.assertNotIn(word, text)

    @unittest.skipUnless(NODE, "no node")
    def test_parse_ev_reads_an_object(self):
        det = dict(code=1, ran=75, waited=12, taken=3.9, peak=880, free=22, limit=None)
        self.assertEqual(len(re.findall(r"function parseEv", PAGE)), 1)
        self.assertNotIn("EV_RX", PAGE)   # no regular expressions over free text on the page
        outs = run_node("const e=[0,'end','1','heavy',2,'d','c',%s];const p=parseEv(e);setLang('ru');const ru=evText(p,'end');setLang('en');"
                        "console.log(JSON.stringify({p,ru,en:evText(p,'end')}))" % json.dumps(det))
        p = outs["p"]
        self.assertEqual((p["code"], p["ran"], p["waited"], p["taken"], p["peak"], p["free"], p["cores"]), (1, 75, 12, 3.9, 880, 22, 2))
        self.assertIsNone(p["limit"])
        self.assertNotRegex(outs["en"], "[\u0400-\u04ff]")   # the English text has no Russian words
        for s in (outs["ru"], outs["en"]):
            for word in ("pid", "JOBS", "heavy-"):
                self.assertNotIn(word, s)
        empty = run_node("console.log(JSON.stringify(parseEv([0,'end','1','heavy',null,'d','c',null])))")
        self.assertIsNone(empty["code"])
        self.assertEqual(run_node("console.log(JSON.stringify(parseEv([0,'end','1','heavy',null,'d','c',{code:0}])))")["code"], 0)

    @unittest.skipUnless(NODE, "no node")
    def test_parse_ev_real_lines(self):
        # lines of a real events.tsv (time, kind, id, class, cores, dir, command, details) through the server's legacy parser
        rows = [
            "2026-12-12 00:12:05\tend\t60070\tlight\t-\tw/x\tgodot --headless --path g\tкод 1, шла 39 с, ждала 0 с, ядер взято 1.0, пик памяти 1306 МБ",
            "2026-12-11 23:59:27\tstart\t83100\theavy\t2\tw/y\tpython3 tool.py\tместо heavy-83100, ждала 7 с, JOBS=2, pid 83148",
            "2026-12-12 00:02:27\tnested\t1920\theavy\t1\tL/.l\ttrue\tвнутри задачи 1920",
            "2026-12-12 00:20:00\tlimit\t555\theavy\t2\tw/x\tbash tools/verify_all.sh\tлимит 600, пик памяти 1306 МБ",
        ]
        evs = []
        for r in rows:
            f = r.split("\t")
            evs.append([0, f[1], f[2], f[3], None if f[4] == "-" else int(f[4]), f[5], f[6], board._legacy_detail(f[7])])
        out = run_node("const rows=%s;setLang('en');console.log(JSON.stringify(rows.map(e=>{const p=parseEv(e);"
                       "return{p,en:evText(p,e[1]),kind:tr['e_'+e[1]]}})))" % json.dumps(evs))
        end, start, nested, limit = out
        self.assertEqual((end["p"]["code"], end["p"]["ran"], end["p"]["taken"], end["p"]["peak"]), (1, 39, 1.0, 1306))
        self.assertEqual(start["p"]["waited"], 7)
        self.assertEqual(limit["p"]["limit"], 600)
        self.assertIn("limit", limit["en"])
        self.assertEqual(nested["kind"], "nested")
        self.assertIsNone(nested["p"]["code"])
        for o in out:
            self.assertNotRegex(o["en"], "[\u0400-\u04ff]|JOBS|heavy-|pid")

    @unittest.skipUnless(NODE, "no node")
    def test_important_events_include_oom(self):
        self.assertIn("QUEUE_EV=new Set(['limit','oom','wait_mem'])", PAGE)
        self.assertIn("oom:'e1'", PAGE)

    def test_every_event_of_the_design_has_a_label(self):
        with open(os.path.join(ROOT, "docs", "DESIGN.md"), encoding="utf-8") as f:
            text = f.read()
        table = text.split("## Journal: `events.jsonl`", 1)[1].split("\n## ", 1)[0]
        evs = re.findall(r"^\| `(\w+)` \|", table, re.M)
        self.assertIn("end", evs)
        self.assertGreaterEqual(len(evs), 8)
        ru, en = PAGE.split("\nen:{", 1)
        for ev in evs + ["fail"]:
            for name, part in (("ru", ru), ("en", en)):
                self.assertIn("e_%s:" % ev, part, "%s label for %s" % (name, ev))

    def test_no_hardcoded_machine_or_names(self):
        with open(os.path.join(ROOT, "corelocks", "board.py"), encoding="utf-8") as f:
            code = f.read()
        self.assertNotRegex(code, "[\u0400-\u04ff]")   # Russian only as escapes in the legacy parser
        for word in ("ts.net", "Godot", "NCPU", "heavy.sh", "memory_pressure"):
            self.assertNotIn(word, code + PAGE)
        self.assertNotIn("||16", PAGE)
        self.assertNotIn("||18", PAGE)
        self.assertIn('<html lang="en">', PAGE)
        self.assertIn("localStorage.getItem('lang')||'en'", PAGE)
        self.assertNotIn("navigator.language", PAGE)
        # Russian lives only inside the T.ru dictionary
        head, rest = PAGE.split("\nru:{", 1)
        ru, tail = rest.split("\nen:{", 1)
        self.assertNotRegex(head + tail, "[\u0400-\u04ff]")

    def test_history_page_and_new_routes_are_wired(self):
        for needle in ("api/runs?", "api/runs.csv?", "api/rollup?", "api/metrics?", "location.hash==='#history'", "hashchange",
                       "id=\"pghist\"", "id=\"pgnow\"", "id=\"tl\"", "type=\"date\""):
            self.assertIn(needle, PAGE)

    @unittest.skipUnless(NODE, "no node")
    def test_new_strings_in_both_languages(self):
        out = run_node("const ks=['tNow','tHist','hMem','hTl','tlHint','hHist','csv','evHint','who_cmd','who_queue','lgThr','swapScale'];"
                       "console.log(JSON.stringify(['ru','en'].map(l=>ks.map(k=>typeof T[l][k]==='function'?T[l][k](30):T[l][k]))))")
        ru, en = out
        self.assertNotIn(None, ru + en)
        self.assertTrue(all(a != b for a, b in zip(ru, en)))
        self.assertIn("ненулев", ru[7])

    def test_polling_pauses_and_keys_come_from_the_server(self):
        for needle in ("if(document.hidden)return;", "visibilitychange", "const KEYMAP=new Map()", "h.keys", "r.key", "Date.now()-HS.at>180000",
                       "dataSince", "class=\"clamp\"" if False else "'clamp'"):
            self.assertIn(needle, PAGE)

    def test_old_files_are_removed_from_the_root(self):
        for n in ("board.py", "test_board.py", "corelocks-board.plist"):
            self.assertFalse(os.path.exists(os.path.join(ROOT, n)), n)


if __name__ == "__main__":
    unittest.main()
