import os
import shutil
import subprocess
import sys
import unittest

from corelocks import init
from tests.base import BIN, Base


class InitTest(Base):
    def init(self, *args, cwd=None):
        return self.cl("init", "--dir", cwd or self.work, *args)

    def setUp(self):
        super().setUp()
        self.work = os.path.join(self.tmp, "proj")
        os.mkdir(self.work)

    def p(self, *a):
        return os.path.join(self.work, *a)

    def test_all_four_targets(self):
        r = self.init("--agents-md", "--claude-md", "--cursor", "--copilot")
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", ".cursor/rules/corelocks.mdc"):
            self.assertIn(init.BEGIN, self.read(self.p(f)), f)
        self.assertIn("created", r.stdout)

    def test_default_targets(self):
        self.init()
        self.assertEqual(sorted(os.listdir(self.work)), ["AGENTS.md", "CLAUDE.md"])

    def test_dir_defaults_to_cwd(self):
        r = self.cl("init")  # cwd of cl() is self.tmp
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "AGENTS.md")))

    def test_twice_unchanged(self):
        self.init("--agents-md", "--claude-md", "--cursor", "--copilot")
        before = {f: self.read(self.p(f)) for f in ("AGENTS.md", "CLAUDE.md", ".cursor/rules/corelocks.mdc")}
        r = self.init("--agents-md", "--claude-md", "--cursor", "--copilot")
        self.assertEqual(r.stdout.count("unchanged"), 4)
        for f, text in before.items():
            self.assertEqual(self.read(self.p(f)), text)
        self.assertFalse(os.path.exists(self.p("AGENTS.md.bak")))

    def test_text_around_block_kept_and_damaged_block_repaired(self):
        self.put(self.p("AGENTS.md"), "# Mine\n\nintro\n")
        self.init("--agents-md")
        text = self.read(self.p("AGENTS.md"))
        self.assertTrue(text.startswith("# Mine\n\nintro\n\n" + init.BEGIN))
        damaged = text.replace("Nested calls", "XXXX").replace("# Mine", "# Mine\n") + "\ntail\n"
        self.put(self.p("AGENTS.md"), damaged)
        r = self.init("--agents-md")
        self.assertIn("updated", r.stdout)
        fixed = self.read(self.p("AGENTS.md"))
        self.assertNotIn("XXXX", fixed)
        self.assertIn("Nested calls", fixed)
        self.assertTrue(fixed.endswith("\ntail\n"))
        self.assertEqual(fixed.count(init.BEGIN), 1)

    def test_bak_outside_git_only_when_changed(self):
        self.put(self.p("CLAUDE.md"), "old text\n")
        self.init("--claude-md")
        self.assertEqual(self.read(self.p("CLAUDE.md.bak")), "old text\n")
        os.unlink(self.p("CLAUDE.md.bak"))
        self.init("--claude-md")  # unchanged: no new .bak
        self.assertFalse(os.path.exists(self.p("CLAUDE.md.bak")))

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_no_bak_inside_git(self):
        subprocess.run(["git", "init", "-q", self.work], check=True)
        self.put(self.p("CLAUDE.md"), "old text\n")
        self.init("--claude-md")
        self.assertIn(init.BEGIN, self.read(self.p("CLAUDE.md")))
        self.assertFalse(os.path.exists(self.p("CLAUDE.md.bak")))

    def test_broken_markers_refused(self):
        for text in ("a\n" + init.BEGIN + "\nno end\n",
                     init.END + "\nonly end\n",
                     (init.BEGIN + "\nx\n" + init.END + "\n") * 2):
            self.put(self.p("AGENTS.md"), text)
            r = self.init("--agents-md", "--claude-md")
            self.assertEqual(r.returncode, 125)
            self.assertEqual(self.read(self.p("AGENTS.md")), text)
            self.assertFalse(os.path.exists(self.p("CLAUDE.md")), "nothing is written when one file is refused")

    def test_cursor_frontmatter(self):
        self.init("--cursor")
        text = self.read(self.p(".cursor/rules/corelocks.mdc"))
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("alwaysApply: true", text.split("---")[1])
        self.assertIn(init.END, text)


if __name__ == "__main__":
    unittest.main()
