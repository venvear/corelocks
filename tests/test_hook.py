import json
import os
import subprocess
import unittest

from corelocks import __version__
from tests.base import BIN, ROOT, Base
import sys


class HookTest(Base):
    def hook(self, command="ls", tool="Bash", raw=None):
        data = raw if raw is not None else json.dumps({"tool_name": tool, "tool_input": {"command": command}})
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], input=data, env=self.env(), universal_newlines=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def test_builtin_reminder(self):
        out = self.hook("xcodebuild -scheme App build")["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertIn("corelocks run --cores 4 -- xcodebuild -scheme App build", out["additionalContext"])
        self.assertNotIn("permissionDecision", out)

    def test_cores_table_wins(self):
        self.cores = {"*xcodebuild *": 3}
        self.write_config()
        out = self.hook("xcodebuild test")["hookSpecificOutput"]
        self.assertIn("--cores 3 -- xcodebuild test", out["additionalContext"])

    def test_compound_command_is_wrapped_and_runs(self):
        out = self.hook("cd a && make -j8")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("-- sh -c 'cd a && make -j8'", out)
        # the suggestion itself must work when executed by a real shell
        os.mkdir(os.path.join(self.tmp, "a"))
        self.put(os.path.join(self.tmp, "a", "Makefile"), "all:\n\t@echo built\n")
        line = out[out.index("corelocks run"):].replace("corelocks", "%s %s" % (sys.executable, BIN), 1)
        r = subprocess.run(["sh", "-c", line], env=self.env(), cwd=self.tmp, universal_newlines=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_silent_cases(self):
        for c in ("corelocks run --cores 2 -- xcodebuild b", "bash x/heavy.sh xcodebuild b", "light.sh pytest -n 4", "ls"):
            self.assertIsNone(self.hook(c), c)

    def test_strict_denies(self):
        self.write_config(strict="true")
        out = self.hook("cargo build")["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("corelocks run --cores 4 -- cargo build", out["permissionDecisionReason"])
        self.assertNotIn("additionalContext", out)

    def test_failures_are_silent(self):
        self.assertIsNone(self.hook(raw="not json"))
        self.assertIsNone(self.hook("xcodebuild x", tool="Read"))
        self.put(os.path.join(self.tmp, "config.ini"), "[corelocks]\nnope = 1\n")
        self.assertIsNone(self.hook("xcodebuild x"))


class PluginTest(unittest.TestCase):
    def load(self, *p):
        with open(os.path.join(ROOT, *p)) as f:
            return json.load(f)

    def test_files(self):
        mp = self.load(".claude-plugin", "marketplace.json")
        pj = self.load("plugin", ".claude-plugin", "plugin.json")
        hk = self.load("plugin", "hooks", "hooks.json")
        self.assertEqual(mp["plugins"][0]["name"], pj["name"])
        self.assertTrue(mp["plugins"][0]["source"].startswith("./"))
        self.assertEqual(pj["version"], __version__)
        cmd = hk["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("corelocks hook claude-code", cmd)
        self.assertEqual(hk["hooks"]["PreToolUse"][0]["matcher"], "Bash")

    def test_skill_frontmatter(self):
        with open(os.path.join(ROOT, "plugin", "skills", "corelocks", "SKILL.md")) as f:
            head = f.read().split("---")[1]
        self.assertIn("name: corelocks", head)
        self.assertIn("description:", head)


if __name__ == "__main__":
    unittest.main()
