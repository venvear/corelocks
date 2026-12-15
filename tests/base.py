"""Shared helpers: every test runs the real CLI against a temporary CORELOCKS_DIR."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin", "corelocks")

# A runner started in the background of a non-interactive shell (`cmd &`) has SIGINT ignored, and children inherit
# that; the SIGINT tests would then send a signal nobody sees. exec resets handlers, so children get the default.
signal.signal(signal.SIGINT, signal.default_int_handler)


class Base(unittest.TestCase):
    pool = 4

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="corelocks-test.")
        self.dir = os.path.join(self.tmp, "state")
        self.pids = []   # only our own processes, stopped by PID
        self.procs = []
        self.cfg_extra = {}
        self.cores = {}
        self.write_config()

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, **kv):
        self.cfg_extra.update(kv)
        base = dict(pool=self.pool, poll=0.2, heavy_min_free_pct=0, light_min_free_pct=0, start_gap=0, fair_after=120,
                    adaptive="off", load_gate="false")  # order-based queue unless a test opts in; the real Mac's load must not leak in
        base.update(self.cfg_extra)
        with open(os.path.join(self.tmp, "config.ini"), "w") as f:
            f.write("[corelocks]\n" + "".join("%s = %s\n" % kv for kv in base.items()))
            f.write("[cores]\n" + "".join("%s = %s\n" % kv for kv in self.cores.items()))

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("CORELOCKS_", "SLOT_")) and k not in
             ("CORES", "JOBS", "SLOT_ID", "LOCKS_DIR")}
        e.update(CORELOCKS_DIR=self.dir, CORELOCKS_CONFIG=os.path.join(self.tmp, "config.ini"))
        e["PYTHONDONTWRITEBYTECODE"] = "1"  # Apple's python 3.9 would put its bytecode cache under a test HOME
        e.update(extra)
        return e

    def cl(self, *args, **kw):
        """Run the CLI to completion; returns CompletedProcess (text)."""
        env = self.env(**kw.pop("env", {}))
        return subprocess.run([sys.executable, BIN] + list(args), env=env, universal_newlines=True, cwd=self.tmp,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=kw.pop("timeout", 60))

    def bg(self, *args, **kw):
        """Start the CLI in the background; returns Popen."""
        p = subprocess.Popen([sys.executable, BIN] + list(args), env=self.env(**kw.pop("env", {})), cwd=self.tmp,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        self.procs.append(p)
        return p

    def events(self):
        out = []
        for name in ("events.jsonl.2", "events.jsonl.1", "events.jsonl"):
            try:
                with open(os.path.join(self.dir, name)) as fh:
                    out += [json.loads(l) for l in fh]
            except OSError:
                pass
        return out

    def ev(self, name, cmd_part=None):
        return [e for e in self.events() if e["ev"] == name and (cmd_part is None or cmd_part in e.get("cmd", ""))]

    def wait_for(self, fn, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            r = fn()
            if r:
                return r
            time.sleep(0.1)
        self.fail("timed out waiting for condition")

    def status(self):
        return json.loads(self.cl("status", "--json").stdout)

    def pid_alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def put(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def read(self, path):
        with open(path) as f:
            return f.read()
