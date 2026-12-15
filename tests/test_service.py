import os
import plistlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from corelocks import service


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        return mock.Mock(returncode=0, stderr="")


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="corelocks-svc.")
        self.addCleanup(shutil.rmtree, self.home, True)
        env = {"HOME": self.home, "CORELOCKS_DIR": os.path.join(self.home, "state"), "CORELOCKS_CONFIG": "/x/c.ini"}
        for p in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "stdout", mock.Mock())):
            p.start()
            self.addCleanup(p.stop)

    def plat(self, name):
        p = mock.patch.object(sys, "platform", name)
        p.start()
        self.addCleanup(p.stop)

    def test_plist(self):
        self.plat("darwin")
        path, text = service.render("0.0.0.0", 3999, ["*.example.net"])
        self.assertTrue(path.endswith("Library/LaunchAgents/io.corelocks.board.plist"))
        d = plistlib.loads(text.encode())
        a = d["ProgramArguments"]
        self.assertEqual(a[:2], [sys.executable, "-I"])
        self.assertTrue(a[2].endswith(os.path.join("bin", "corelocks")))
        self.assertEqual(a[3:], ["board", "--host", "0.0.0.0", "--port", "3999", "--allow-host", "*.example.net"])
        self.assertEqual(d["EnvironmentVariables"]["CORELOCKS_DIR"], os.path.join(self.home, "state"))
        self.assertEqual(d["EnvironmentVariables"]["CORELOCKS_CONFIG"], "/x/c.ini")
        self.assertTrue(d["RunAtLoad"] and d["KeepAlive"])
        self.assertEqual(d["ThrottleInterval"], 30)
        self.assertTrue(d["StandardOutPath"].endswith("board.log"))

    def test_unit(self):
        self.plat("linux")
        path, text = service.render("127.0.0.1", 3004, [])
        self.assertTrue(path.endswith(".config/systemd/user/corelocks-board.service"))
        for s in ("ExecStart=", " board --host 127.0.0.1 --port 3004", "Restart=always", "RestartSec=30",
                  'Environment="CORELOCKS_DIR=', "WantedBy=default.target"):
            self.assertIn(s, text)

    def test_install_uninstall_darwin(self):
        self.plat("darwin")
        run = Runner()
        self.assertEqual(service.install(run=run), 0)
        path = service._path()
        self.assertTrue(os.path.exists(path))
        self.assertEqual([c[:2] for c in run.calls], [["launchctl", "bootout"], ["launchctl", "bootstrap"]])
        self.assertEqual(run.calls[1][2:], ["gui/%d" % os.getuid(), path])
        run.calls.clear()
        self.assertEqual(service.uninstall(run=run), 0)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(run.calls[0][:2], ["launchctl", "bootout"])
        self.assertEqual(service.uninstall(run=run), 0)  # nothing installed: still 0

    def test_install_uninstall_linux(self):
        self.plat("linux")
        run = Runner()
        service.install(run=run)
        self.assertEqual([c[2] for c in run.calls], ["daemon-reload", "enable"])
        self.assertIn("--now", run.calls[1])
        service.uninstall(run=run)
        self.assertFalse(os.path.exists(service._path()))

    def test_print_writes_nothing(self):
        self.plat("linux")
        run = Runner()
        service.install(print_only=True, run=run)
        self.assertEqual(run.calls, [])
        self.assertFalse(os.path.exists(service._path()))
        self.assertFalse(os.path.exists(os.path.join(self.home, "state")))

    def test_unsupported_platform(self):
        self.plat("win32")
        with self.assertRaises(ValueError):
            service.install(run=Runner())

    def test_win32_exit_125(self):
        from corelocks import cli
        self.plat("win32")
        with mock.patch.object(sys, "stderr", mock.Mock()):
            self.assertEqual(cli.main(["service", "install"]), 125)

    def test_cli_print(self):
        import subprocess
        from tests.base import BIN
        r = subprocess.run([sys.executable, BIN, "service", "install", "--print"], env=dict(os.environ, HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
