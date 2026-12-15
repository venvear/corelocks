"""Packaging: install.sh, config.example.ini, versions, README commands."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from corelocks import __version__
from corelocks.config import DEFAULTS, Config
from tests.base import BIN, ROOT


def path(*p):
    return os.path.join(ROOT, *p)


def read(*p):
    with open(path(*p), encoding="utf-8") as f:
        return f.read()


def clean_env(home):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("XDG_", "CORELOCKS_")) and k not in ("LOCKS_DIR", "CORES", "JOBS", "SLOT_TIMEOUT")}
    env["HOME"] = home
    return env


class Install(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="corelocks-home.")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = clean_env(self.home)
        self.link = os.path.join(self.home, ".local", "bin", "corelocks")
        self.conf = os.path.join(self.home, ".config", "corelocks", "config.ini")
        self.state = os.path.join(self.home, ".local", "state", "corelocks")

    def conf_text(self):
        with open(self.conf, encoding="utf-8") as f:
            return f.read()

    def install(self):
        return subprocess.run(["sh", path("install.sh")], env=self.env, capture_output=True, text=True, timeout=60)

    def test_install(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.realpath(self.link), os.path.realpath(BIN))
        self.assertEqual(os.stat(self.state).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        self.assertEqual(read("config.example.ini"), self.conf_text())
        self.assertIn("not in PATH", r.stdout)

    def test_second_run_keeps_config(self):
        self.assertEqual(self.install().returncode, 0)
        with open(self.conf, "a") as f:
            f.write("# mine\n")
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("kept", r.stdout)
        self.assertTrue(self.conf_text().endswith("# mine\n"))

    def test_smoke(self):
        self.assertEqual(self.install().returncode, 0)
        v = subprocess.run([self.link, "--version"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(v.stdout.strip(), "corelocks " + __version__)
        r = subprocess.run([self.link, "run", "--cores", "1", "--", "true"], env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0)
        s = subprocess.run([self.link, "status", "--json"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(s.returncode, 0, s.stderr)
        json.loads(s.stdout)

    def test_syntax(self):
        self.assertEqual(subprocess.run(["sh", "-n", path("install.sh")]).returncode, 0)

    @unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
    def test_shellcheck(self):
        self.assertEqual(subprocess.run(["shellcheck", path("install.sh")]).returncode, 0)


class Unsupported(unittest.TestCase):
    def test_import_on_non_posix_is_one_message(self):
        r = subprocess.run([sys.executable, "-I", "-c", "import sys, os; sys.path.insert(0, %r); os.name = 'nt'; import corelocks"
                            % ROOT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Windows is not supported", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_install_refuses_unknown_system(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "uname"), "w") as f:
                f.write("#!/bin/sh\necho MINGW64_NT-10.0\n")
            os.chmod(os.path.join(d, "uname"), 0o755)
            env = clean_env(d)
            env["PATH"] = d + os.pathsep + os.environ["PATH"]
            r = subprocess.run(["sh", path("install.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("only macOS and Linux", r.stderr)


class ConfigExample(unittest.TestCase):
    def test_equals_defaults(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        empty = os.path.join(d, "empty.ini")
        open(empty, "w").close()
        self.assertEqual(Config(path("config.example.ini")).v, Config(empty).v)

    def test_every_key_mentioned(self):
        text = read("config.example.ini")
        for k in DEFAULTS:
            self.assertRegex(text, r"(?m)^# %s =" % re.escape(k), k)


class Versions(unittest.TestCase):
    def test_one_version(self):
        m = re.search(r"(?m)^## \[([^\]]+)\]", read("CHANGELOG.md"))
        self.assertEqual(m.group(1), __version__)
        plugin = path("plugin", ".claude-plugin", "plugin.json")
        if os.path.exists(plugin):
            self.assertEqual(json.loads(read("plugin", ".claude-plugin", "plugin.json"))["version"], __version__)


class Readme(unittest.TestCase):
    def test_shell_blocks_paste_into_zsh(self):  # interactive zsh does not treat # as a comment
        for block in re.findall(r"(?s)```sh\n(.*?)```", read("README.md")):
            self.assertNotIn("#", block)

    def test_commands_answer_help(self):
        subs = re.findall(r"(?m)^\| `corelocks ([a-z-]+)`", read("README.md"))
        self.assertGreaterEqual(len(subs), 10)
        for sub in subs:
            r = subprocess.run([sys.executable, "-I", BIN, sub, "--help"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, "%s: %s" % (sub, r.stderr))


if __name__ == "__main__":
    unittest.main()
