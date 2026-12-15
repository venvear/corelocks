import os
import sys
import time
import unittest

from tests.base import Base


class DoctorTest(Base):
    def doctor(self, **env):
        r = self.cl("doctor", env=env)
        lines = {}
        for l in r.stdout.splitlines():
            level, rest = l.split(None, 1)
            lines[rest.split(":")[0]] = (level, rest)
        return r, lines

    def test_clean_dir(self):
        os.makedirs(self.dir, mode=0o700)
        r, ln = self.doctor()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("fail", [v[0] for v in ln.values()])
        self.assertEqual(ln["config"][0], "ok")

    def test_missing_ps_fails(self):
        empty = os.path.join(self.tmp, "nobin")
        os.makedirs(empty)
        r, ln = self.doctor(PATH=empty)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(ln["ps"][0], "fail")
        self.assertIn("procps", ln["ps"][1])

    def test_missing_dir_is_warn_and_not_created(self):
        r, ln = self.doctor()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(ln["state dir"][0], "warn")
        self.assertFalse(os.path.exists(self.dir))

    def test_unknown_key_fails(self):
        self.put(os.path.join(self.tmp, "config.ini"), "[corelocks]\nnope = 1\n")
        r, ln = self.doctor()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(ln["config"][0], "fail")
        self.assertIn("nope", ln["config"][1])

    def test_open_permissions_warn(self):
        os.makedirs(self.dir)
        os.chmod(self.dir, 0o755)
        r, ln = self.doctor()
        self.assertEqual(ln["permissions"][0], "warn")
        self.assertIn("chmod 700", ln["permissions"][1])
        self.assertEqual(r.returncode, 0)

    def test_state_dir_is_file(self):
        self.put(self.dir, "x")
        r, ln = self.doctor()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(ln["state dir"][0], "fail")

    def test_pool_above_ncpu_warns(self):
        self.write_config(pool=(os.cpu_count() or 2) + 4)
        r, ln = self.doctor()
        self.assertEqual(ln["pool"][0], "warn")

    def test_path_without_corelocks_warns(self):
        r, ln = self.doctor(PATH="/usr/bin:/bin")
        self.assertEqual(ln["path"][0], "warn")

    def test_old_bash_job_warns(self):
        os.makedirs(os.path.join(self.dir, "now"), mode=0o700)
        self.put(os.path.join(self.dir, "now", "heavy-1"),
                 "%d\t%d\t/x\t-\t\tcmd\t2\n" % (os.getpid(), int(time.time())))
        r, ln = self.doctor()
        self.assertEqual(ln["old jobs"][0], "warn")

    def test_creates_nothing(self):
        os.makedirs(self.dir, mode=0o700)
        r, ln = self.doctor()
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
