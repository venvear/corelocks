import os
import shutil
import subprocess
import unittest

from tests.base import BIN, ROOT, Base

COMPAT = os.path.join(ROOT, "compat")


class CompatTest(Base):
    def sh(self, script, *args, **env):
        e = self.env(CORELOCKS_BIN=BIN, **env)
        return subprocess.run(["bash", os.path.join(COMPAT, script)] + list(args), env=e, cwd=self.tmp,
                              universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def test_heavy_cores_env(self):
        self.write_config(export_jobs="JOBS")
        r = self.sh("heavy.sh", "sh", "-c", "echo $JOBS", CORES="2")
        self.assertEqual(r.stdout.strip(), "2", r.stderr)

    def test_light_keeps_double_dash(self):
        r = self.sh("light.sh", "echo", "a", "--", "b")
        self.assertEqual(r.stdout.strip(), "a -- b", r.stderr)

    def test_exit_code_passes(self):
        self.assertEqual(self.sh("heavy.sh", "sh", "-c", "exit 42").returncode, 42)
        self.assertEqual(self.sh("light.sh", "sh", "-c", "exit 42").returncode, 42)

    def test_status_and_clean(self):
        self.assertEqual(self.sh("status.sh", "--cores").returncode, 0)
        self.assertEqual(self.sh("status.sh", "--clean").returncode, 0)

    def test_syntax_and_executable(self):
        for n in ("heavy.sh", "light.sh", "status.sh"):
            p = os.path.join(COMPAT, n)
            self.assertTrue(os.access(p, os.X_OK), n)
            self.assertEqual(subprocess.run(["bash", "-n", p]).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck(self):
        self.assertEqual(subprocess.run(["shellcheck", "-s", "bash"] + [os.path.join(COMPAT, n) for n in
                                                                        ("heavy.sh", "light.sh", "status.sh")]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
