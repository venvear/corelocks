"""Python fcntl.flock and macOS lockf(1) on one file exclude each other (needed to switch the
live queue from bash to Python without stopping it). Skipped where there is no lockf(1)."""
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from corelocks.pool import flock_open  # noqa: E402


@unittest.skipUnless(shutil.which("lockf"), "no lockf(1) on this system")
class LockfCompat(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="corelocks-compat.")
        self.f = os.path.join(self.d, "pool.lock")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def lockf(self, *cmd, t="0"):
        return subprocess.run(["lockf", "-s", "-t", t, "-k", self.f] + list(cmd)).returncode

    def test_python_holds_lockf_refused(self):
        fd = flock_open(self.f)
        self.assertEqual(self.lockf("true"), 75)  # EX_TEMPFAIL: lock is busy
        os.close(fd)
        self.assertEqual(self.lockf("true"), 0)

    def test_lockf_holds_python_refused(self):
        p = subprocess.Popen(["lockf", "-s", "-t", "5", "-k", self.f, "sleep", "3"])
        try:
            time.sleep(0.7)
            self.assertIsNone(flock_open(self.f, timeout=0.3))
            p.wait()
            fd = flock_open(self.f, timeout=2)
            self.assertIsNotNone(fd)
        finally:
            p.wait()

    def test_lockf_unlinks_without_k_and_python_notices(self):
        """Without -k lockf deletes the file on exit (the bash scripts do not pass -k). A Python waiter that locked
        the old inode must notice and retry on the new file instead of believing it owns the lock."""
        open(self.f, "w").close()
        p = subprocess.Popen(["lockf", "-s", "-t", "5", self.f, "sleep", "1.5"])
        time.sleep(0.5)
        t = time.time()
        fd = flock_open(self.f, timeout=5)
        self.assertIsNotNone(fd)
        self.assertGreater(time.time() - t, 0.5)  # waited for lockf
        self.assertEqual(os.fstat(fd).st_ino, os.stat(self.f).st_ino)
        p.wait()


if __name__ == "__main__":
    unittest.main()
