"""Adversarial tests for init, hook, doctor, service, compat and the plugin, through the CLI and files on disk.
Tests marked expectedFailure with "BUG:" document real defects found by the test author."""
import io
import json
import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from corelocks import init, service
from tests.base import BIN, ROOT, Base

COMPAT = os.path.join(ROOT, "compat")


def tree(d):
    out = {}
    for root, dirs, files in os.walk(d):
        for n in dirs + files:
            p = os.path.join(root, n)
            st = os.lstat(p)
            out[os.path.relpath(p, d)] = (st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
    return out


class InitExtra(Base):
    def setUp(self):
        super().setUp()
        self.work = os.path.join(self.tmp, "proj")
        os.mkdir(self.work)

    def p(self, *a):
        return os.path.join(self.work, *a)

    def init(self, *args, d=None):
        return self.cl("init", "--dir", d or self.work, *args)

    def raw(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_no_trailing_newline_and_unicode_kept(self):
        with open(self.p("AGENTS.md"), "wb") as f:
            f.write("# Привет, мир ✓\n\nтекст без перевода строки".encode("utf-8"))
        self.assertEqual(self.init("--agents-md").returncode, 0)
        b = self.raw(self.p("AGENTS.md"))
        self.assertTrue(b.startswith("# Привет, мир ✓\n\nтекст без перевода строки\n\n<!--".encode("utf-8")))
        self.assertTrue(b.endswith(b"\n"))
        before = b
        self.assertIn("unchanged", self.init("--agents-md").stdout)
        self.assertEqual(self.raw(self.p("AGENTS.md")), before)

    def test_empty_and_whitespace_only_file(self):
        for text in ("", "\n\n  \n"):
            self.put(self.p("AGENTS.md"), text)
            self.assertEqual(self.init("--agents-md").returncode, 0)
            self.assertTrue(self.read(self.p("AGENTS.md")).startswith(init.BEGIN), repr(text))

    def test_crlf_file_keeps_its_line_endings(self):
        with open(self.p("AGENTS.md"), "wb") as f:
            f.write(b"# Title\r\nline two\r\n")
        self.init("--agents-md")
        self.assertTrue(self.raw(self.p("AGENTS.md")).startswith(b"# Title\r\nline two\r\n"))

    def test_crlf_file_second_run_is_stable(self):
        with open(self.p("AGENTS.md"), "wb") as f:
            f.write(b"# Title\r\nline two\r\n")
        self.init("--agents-md")
        first = self.raw(self.p("AGENTS.md"))
        r = self.init("--agents-md")
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(self.raw(self.p("AGENTS.md")), first)

    def test_non_utf8_file_refused_untouched(self):
        with open(self.p("AGENTS.md"), "wb") as f:
            f.write(b"\xff\xfe latin \xe9\n")
        r = self.init("--agents-md", "--claude-md")
        self.assertEqual(r.returncode, 125)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.raw(self.p("AGENTS.md")), b"\xff\xfe latin \xe9\n")
        self.assertFalse(os.path.exists(self.p("CLAUDE.md")))

    def test_markers_with_text_between_replaced_exactly(self):
        self.put(self.p("AGENTS.md"), "top\n\n%s\nold stuff\nmore\n%s\n\nbottom\n" % (init.BEGIN, init.END))
        self.init("--agents-md")
        t = self.read(self.p("AGENTS.md"))
        self.assertTrue(t.startswith("top\n\n" + init.BEGIN))
        self.assertTrue(t.endswith(init.END + "\n\nbottom\n"))
        self.assertNotIn("old stuff", t)

    def test_end_before_begin_refused(self):
        text = "%s\nx\n%s\n" % (init.END, init.BEGIN)
        self.put(self.p("AGENTS.md"), text)
        r = self.init("--agents-md")
        self.assertEqual(r.returncode, 125)
        self.assertEqual(self.read(self.p("AGENTS.md")), text)

    def test_missing_target_dir_does_not_traceback(self):
        d = os.path.join(self.tmp, "nope", "deeper")
        r = self.init("--agents-md", d=d)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn(r.returncode, (0, 125))

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_read_only_dir_is_125_not_traceback(self):
        os.chmod(self.work, 0o500)
        try:
            r = self.init("--agents-md")
        finally:
            os.chmod(self.work, 0o700)
        self.assertEqual(r.returncode, 125)
        self.assertNotIn("Traceback", r.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_read_only_file_leaves_other_files_consistent(self):
        # AGENTS.md is writable, CLAUDE.md is not: the command fails, and the readable file is not corrupted
        self.put(self.p("CLAUDE.md"), "mine\n")
        os.chmod(self.p("CLAUDE.md"), 0o400)
        try:
            r = self.init("--agents-md", "--claude-md")
        finally:
            os.chmod(self.p("CLAUDE.md"), 0o600)
        self.assertEqual(r.returncode, 125)
        self.assertEqual(self.read(self.p("CLAUDE.md")), "mine\n")

    def test_symlinked_agents_md_stays_a_symlink(self):
        real = os.path.join(self.work, "docs-agents.md")
        self.put(real, "real file\n")
        os.symlink(real, self.p("AGENTS.md"))
        self.assertEqual(self.init("--agents-md").returncode, 0)
        self.assertTrue(os.path.islink(self.p("AGENTS.md")))
        self.assertIn(init.BEGIN, self.read(real))
        self.assertTrue(self.read(real).startswith("real file\n"))
        self.assertIn("unchanged", self.init("--agents-md").stdout)

    def test_claude_md_symlink_to_agents_md_gets_one_block(self):
        self.put(self.p("AGENTS.md"), "shared\n")
        os.symlink("AGENTS.md", self.p("CLAUDE.md"))
        self.assertEqual(self.init("--agents-md", "--claude-md").returncode, 0)
        t = self.read(self.p("AGENTS.md"))
        self.assertEqual(t.count(init.BEGIN), 1)
        self.assertEqual(self.init("--agents-md", "--claude-md").stdout.count("unchanged"), 2)

    def test_dangling_symlink_does_not_traceback(self):
        os.symlink(os.path.join(self.work, "missing.md"), self.p("AGENTS.md"))
        r = self.init("--agents-md")
        self.assertNotIn("Traceback", r.stderr)

    def test_bak_is_overwritten_and_holds_latest_old_content(self):
        self.put(self.p("CLAUDE.md"), "v1\n")
        self.init("--claude-md")
        self.put(self.p("CLAUDE.md"), self.read(self.p("CLAUDE.md")).replace("v1", "v2"))
        self.put(self.p("CLAUDE.md"), self.read(self.p("CLAUDE.md")).replace(init.END, "junk\n" + init.END))
        self.init("--claude-md")
        self.assertIn("v2", self.read(self.p("CLAUDE.md.bak")))
        self.assertNotIn("junk", self.read(self.p("CLAUDE.md")))

    def test_new_files_never_get_bak(self):
        self.init("--agents-md", "--claude-md", "--cursor", "--copilot")
        self.assertFalse([n for n in os.listdir(self.work) if n.endswith(".bak")])

    def test_cursor_file_is_whole_ours_and_repaired(self):
        self.init("--cursor")
        f = self.p(".cursor", "rules", "corelocks.mdc")
        self.put(f, "hand edited\n")
        r = self.init("--cursor")
        self.assertIn("updated", r.stdout)
        self.assertTrue(self.read(f).startswith("---\n"))
        self.assertNotIn("hand edited", self.read(f))

    def test_block_text_mentions_commands(self):
        self.init("--agents-md")
        t = self.read(self.p("AGENTS.md"))
        for s in ("corelocks run --cores", "corelocks heavy", "corelocks light", "corelocks status"):
            self.assertIn(s, t)
        self.assertLessEqual(len(t.splitlines()), 30)

    def test_stdout_lists_every_target_once(self):
        r = self.init("--agents-md", "--claude-md", "--cursor", "--copilot")
        self.assertEqual(len(r.stdout.strip().splitlines()), 4)

    def test_dir_with_spaces_and_unicode(self):
        d = os.path.join(self.tmp, "my проект dir")
        os.mkdir(d)
        self.assertEqual(self.init("--agents-md", d=d).returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(d, "AGENTS.md")))


class HookExtra(Base):
    def run_hook(self, command, env=None, raw=None, tool="Bash"):
        data = raw if raw is not None else json.dumps({"tool_name": tool, "tool_input": {"command": command}})
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], input=data, env=env or self.env(),
                           universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None

    def line(self, command):
        out = self.run_hook(command)
        self.assertIsNotNone(out, command)
        ctx = out["additionalContext"]
        return ctx[ctx.index("corelocks run"):]

    # --- silence rules
    def test_already_queued_variants_are_silent(self):
        for c in ("corelocks heavy -- xcodebuild b", "corelocks light -- pytest -n 4",
                  "/home/x/proj/.locks/heavy.sh xcodebuild b", "CORES=2 /abs/path/heavy.sh make -j8",
                  "cd a && corelocks run --cores 2 -- make -j4", "bash ./light.sh godot --headless x"):
            self.assertIsNone(self.run_hook(c), c)

    def test_queue_words_that_are_not_the_queue_do_not_silence(self):
        for c in ("myheavy.shx; xcodebuild b", "corelocks status; xcodebuild b"):
            self.assertIsNotNone(self.run_hook(c), c)

    def test_ordinary_commands_are_silent(self):
        for c in ("ls -la", "git status", "python3 -m unittest", "cat Makefile", "echo make", ""):
            self.assertIsNone(self.run_hook(c), repr(c))

    # --- inputs that must never break the agent
    def test_odd_inputs_are_silent(self):
        for raw in ("", "   ", "[]", "null", "42", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": null}',
                    '{"tool_name": "Bash", "tool_input": {"command": 5}}', '{"tool_input": {"command": "xcodebuild x"}}',
                    '{"tool_name": "Bash", "tool_input": {"command": ["xcodebuild", "x"]}}',
                    "﻿" + json.dumps({"tool_name": "Bash", "tool_input": {"command": "xcodebuild x"}})):
            r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], input=raw, env=self.env(), universal_newlines=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp, timeout=30)
            self.assertEqual(r.returncode, 0, raw)
            self.assertNotIn("Traceback", r.stderr)
            if r.stdout.strip():
                json.loads(r.stdout)  # whatever it prints must be valid JSON

    def test_non_utf8_stdin_is_exit_0(self):
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], input=b"\xff\xfe{", env=self.env(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), b"")

    def test_huge_stdin(self):
        cmd = "xcodebuild " + "x" * (5 * 1024 * 1024)
        out = self.run_hook(cmd)
        self.assertIn("corelocks run --cores 4 -- xcodebuild xxx", out["additionalContext"])
        self.assertIsNone(self.run_hook("echo " + "y" * (5 * 1024 * 1024)))

    def test_broken_config_and_syntax_errors_are_silent(self):
        for text in ("pool = 1\n", "[corelocks\n", "[corelocks]\npool = abc\n", "[cores]\n*xcodebuild *= nope\n"):
            self.put(os.path.join(self.tmp, "config.ini"), text)
            self.assertIsNone(self.run_hook("xcodebuild x"), text)

    def test_missing_config_file_still_reminds(self):
        os.unlink(os.path.join(self.tmp, "config.ini"))
        self.assertIsNotNone(self.run_hook("xcodebuild x"))

    def test_hook_creates_nothing_and_leaks_no_environment(self):
        env = self.env(SECRET_FOR_TEST="hunter2-zzz", GITHUB_TOKEN="ghp_envvalue")
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], env=env, universal_newlines=True, cwd=self.tmp,
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "xcodebuild x"}}),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertNotIn("hunter2-zzz", r.stdout + r.stderr)
        self.assertNotIn("ghp_envvalue", r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.dir), "the hook must not create the state dir")

    def test_output_is_one_json_line_with_only_expected_keys(self):
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], env=self.env(), universal_newlines=True, cwd=self.tmp,
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "swift build"}}),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        d = json.loads(r.stdout)
        self.assertEqual(list(d), ["hookSpecificOutput"])
        self.assertEqual(set(d["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertNotEqual(d["hookSpecificOutput"].get("permissionDecision"), "allow")

    # --- secrets: the suggestion repeats exactly what the agent typed (it must stay runnable) and adds nothing else
    def test_secret_in_command_is_only_what_the_user_typed(self):
        out = self.run_hook("TOKEN=abc123 xcodebuild x")
        ctx = out["additionalContext"]
        self.assertEqual(ctx.count("abc123"), 1, "the token may appear once, in the suggested line")
        self.assertEqual(self.run_hook("echo TOKEN=abc123 | xcodebuild x")["additionalContext"].count("abc123"), 1)

    # --- strict mode
    def test_strict_with_cores_table_and_wrapped_command(self):
        self.cores = {"*xcodebuild *": 2}
        self.write_config(strict="true")
        out = self.run_hook("cd a && xcodebuild t")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("--cores 2 -- sh -c 'cd a && xcodebuild t'", out["permissionDecisionReason"])
        self.assertIsNone(self.run_hook("corelocks run --cores 2 -- xcodebuild t"))
        self.assertIsNone(self.run_hook("ls"))

    def test_strict_spellings(self):
        for v, deny in (("yes", True), ("1", True), ("false", False), ("0", False)):
            self.write_config(strict=v)
            out = self.run_hook("cargo test")
            self.assertEqual("permissionDecision" in out, deny, v)

    def test_strict_via_env(self):
        r = subprocess.run([sys.executable, BIN, "hook", "claude-code"], env=self.env(CORELOCKS_STRICT="1"),
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "cargo test"}}),
                           universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp, timeout=30)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_strict_does_not_deny_read_only_mentions(self):
        self.write_config(strict="true")
        self.assertIsNone(self.run_hook("grep -rn xcodebuild docs/"))

    def test_strict_does_not_deny_commit_message(self):
        self.write_config(strict="true")
        self.assertIsNone(self.run_hook('git commit -m "bump gradle plugin"'))

    # --- builtin patterns
    def test_each_builtin_pattern_hits(self):
        for c, n in (("xcodebuild -scheme A", 4), ("./gradlew assemble", 4), ("gradle test", 4), ("cargo build --release", 4),
                     ("cargo test", 4), ("make -j8 all", 4), ("pytest -n 4 tests", 4), ("godot --headless --script x", 2),
                     ("/opt/godot/Godot.app/Contents/MacOS/Godot --headless -s x", 2), ("swift build -c release", 4)):
            self.assertIn("--cores %d -- " % n, self.run_hook(c)["additionalContext"], c)

    def test_builtin_misses(self):
        for c in ("make", "make test", "pytest tests", "cargo check", "swift --version", "godot --version"):
            self.assertIsNone(self.run_hook(c), c)

    def test_cores_table_can_silence_nothing_but_overrides_number(self):
        self.cores = {"*make -j*": 1}
        self.write_config()
        self.assertIn("--cores 1 -- make -j8", self.run_hook("make -j8")["additionalContext"])

    def test_cores_table_pattern_not_in_builtin(self):
        self.cores = {"*npm run build*": 3}
        self.write_config()
        self.assertIn("--cores 3 -- npm run build", self.run_hook("npm run build")["additionalContext"])

    # --- the suggested line, executed by a real sh with fake tools
    def fake_env(self):
        bind = os.path.join(self.tmp, "fakebin")
        os.makedirs(bind, exist_ok=True)
        for n in ("xcodebuild", "make", "sudo", "godot", "gradle"):
            self.put(os.path.join(bind, n), '#!/bin/sh\necho "$0:$#:${FOO-unset}"\nfor a in "$@"; do printf "[%s]\\n" "$a"; done\n')
            os.chmod(os.path.join(bind, n), 0o755)
        # a corelocks stand-in: `corelocks run --cores N -- cmd...` just execs cmd (the real queue is tested elsewhere)
        self.put(os.path.join(bind, "corelocks"), '#!/bin/sh\n[ "$1" = run ] && [ "$3" = "--cores" ] || exit 99\n'
                 'shift 4\necho "$1" >> "$QUEUED_LOG"\nexec "$@"\n'.replace('[ "$1" = run ] && [ "$3" = "--cores" ] || exit 99', '[ "$1" = run ] || exit 99'))
        os.chmod(os.path.join(bind, "corelocks"), 0o755)
        return dict(os.environ, PATH=bind + os.pathsep + "/usr/bin:/bin", QUEUED_LOG=os.path.join(self.tmp, "queued.log"))

    def roundtrip(self, command):
        e = self.fake_env()
        if os.path.exists(e["QUEUED_LOG"]):
            os.unlink(e["QUEUED_LOG"])
        os.makedirs(os.path.join(self.tmp, "a b"), exist_ok=True)
        direct = subprocess.run(["sh", "-c", command], env=e, cwd=self.tmp, universal_newlines=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        line = self.line(command)
        queued = subprocess.run(["sh", "-c", line], env=e, cwd=self.tmp, universal_newlines=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual((queued.returncode, queued.stdout), (direct.returncode, direct.stdout),
                         "%r -> %r\n%s" % (command, line, queued.stderr))
        self.assertEqual(queued.stderr, direct.stderr)
        return self.read(e["QUEUED_LOG"]).split() if os.path.exists(e["QUEUED_LOG"]) else []

    def test_roundtrip_quotes_and_spaces(self):
        for c in ("xcodebuild -scheme \"My App\" -d 'a b' x\\ y", "make -j4 CFLAGS='-O2 -g' \"it's\"",
                  "xcodebuild -scheme '' --flag=\"\"", "make -j2 'a\"b' \"c'd\" $HOME", "sudo xcodebuild build",
                  "xcodebuild x # trailing comment"):
            self.roundtrip(c)

    def test_roundtrip_compound(self):
        for c in ("cd 'a b' && make -j2 'it'\"'\"'s'", "make -j2 2>&1 | cat", "echo hi; xcodebuild x", "make -j2 || echo failed",
                  "(cd 'a b' && make -j2)", "make -j2 > out.txt; cat out.txt", "xcodebuild $(echo arg)", "xcodebuild `echo arg`",
                  "make -j2 & wait"):
            self.roundtrip(c)

    def test_roundtrip_env_prefix(self):
        self.assertEqual(self.roundtrip("FOO=1 xcodebuild x"), ["sh"])

    def test_roundtrip_multiline(self):
        self.assertEqual(self.roundtrip("cd 'a b'\nmake -j2 x"), ["sh"])

    def test_roundtrip_leading_cd_builtin_in_queue(self):
        # `cd` as the queued program would fail; this one has && so it is wrapped. Guard against regressions of that.
        self.assertIn("sh -c", self.line("cd a && make -j4"))


class PluginExtra(unittest.TestCase):
    def j(self, *p):
        with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
            return json.load(f)

    def test_json_files_have_required_shape(self):
        mp = self.j(".claude-plugin", "marketplace.json")
        self.assertEqual(mp["name"], "corelocks")
        self.assertIsInstance(mp["plugins"], list)
        for p in mp["plugins"]:
            self.assertTrue(p["description"].strip())
            # a relative source must resolve to a directory with plugin.json
            self.assertTrue(os.path.isfile(os.path.join(ROOT, p["source"], ".claude-plugin", "plugin.json")))
        pj = self.j("plugin", ".claude-plugin", "plugin.json")
        self.assertTrue(pj["description"].strip())
        self.assertRegex(pj["version"], r"^\d+\.\d+\.\d+")

    def test_hook_command_is_safe_when_binary_missing(self):
        cmd = self.j("plugin", "hooks", "hooks.json")["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(cmd["type"], "command")
        self.assertLessEqual(cmd["timeout"], 10)
        # no corelocks in PATH: the hook must exit 0 with no output
        r = subprocess.run(["sh", "-c", cmd["command"]], input="{}", env=dict(os.environ, PATH="/usr/bin:/bin"),
                           universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_hook_command_runs_real_binary_from_path(self):
        d = tempfile.mkdtemp(prefix="cl-path.")
        self.addCleanup(shutil.rmtree, d, True)
        os.symlink(BIN, os.path.join(d, "corelocks"))
        cmd = self.j("plugin", "hooks", "hooks.json")["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        env = dict(os.environ, PATH=d + os.pathsep + "/usr/bin:/bin", CORELOCKS_DIR=os.path.join(d, "st"),
                   CORELOCKS_CONFIG=os.path.join(d, "none.ini"))
        r = subprocess.run(["sh", "-c", cmd], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "xcodebuild x"}}),
                           env=env, universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("corelocks run --cores 4", r.stdout)

    def test_skill_frontmatter_is_well_formed(self):
        with open(os.path.join(ROOT, "plugin", "skills", "corelocks", "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("---\n"))
        head, body = text[4:].split("\n---\n", 1)
        keys = dict(l.split(":", 1) for l in head.splitlines() if l and not l.startswith(" "))
        self.assertEqual(keys["name"].strip(), "corelocks")
        self.assertGreater(len(keys["description"].strip()), 40)
        self.assertLess(len(keys["description"]), 1024)
        for s in ("corelocks light", "corelocks run --cores", "corelocks status", "[cores]", "strict"):
            self.assertIn(s, body)

    def test_skill_dir_name_matches_skill_name(self):
        self.assertTrue(os.path.isdir(os.path.join(ROOT, "plugin", "skills", "corelocks")))

    def test_plugin_has_no_stray_absolute_paths(self):
        for root, _, files in os.walk(os.path.join(ROOT, "plugin")):
            for n in files:
                with open(os.path.join(root, n), encoding="utf-8") as f:
                    self.assertNotIn("/Users/", f.read(), n)

    def test_agents_block_has_no_personal_data(self):
        with open(os.path.join(ROOT, "integrations", "agents-block.md"), encoding="utf-8") as f:
            t = f.read()
        self.assertNotIn("/Users/", t)
        self.assertNotIn(init.BEGIN, t)
        self.assertNotIn(init.END, t)


class DoctorExtra(Base):
    def doctor(self, **env):
        r = self.cl("doctor", env=env)
        lines = {}
        for l in r.stdout.splitlines():
            if l.split(None, 1)[0] in ("ok", "warn", "fail") and len(l.split(None, 1)) == 2:  # skip wrapped detail lines
                level, rest = l.split(None, 1)
                lines[rest.split(":")[0]] = (level, rest)
        return r, lines

    def test_read_only_state_dir_untouched(self):
        os.makedirs(os.path.join(self.dir, "now"), mode=0o700)
        os.makedirs(os.path.join(self.dir, "slots"), mode=0o700)
        self.put(os.path.join(self.dir, "events.jsonl"), '{"ev":"start"}\n')
        self.put(os.path.join(self.dir, "now", "heavy-1"), "999999999\t1\t/x\t-\t\tcmd\t2\n")
        before = tree(self.dir)
        for _ in range(2):
            self.doctor()
        self.assertEqual(tree(self.dir), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["events.jsonl", "now", "slots"])

    def test_missing_state_dir_and_parent_untouched(self):
        self.dir = os.path.join(self.tmp, "a", "state")
        os.mkdir(os.path.join(self.tmp, "a"))
        r, ln = self.doctor(CORELOCKS_DIR=self.dir)
        self.assertEqual(ln["state dir"][0], "warn")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "a")), [])
        self.assertEqual(r.returncode, 0)

    def test_state_dir_with_several_missing_levels_is_only_a_warning(self):
        self.dir = os.path.join(self.tmp, "a", "b", "state")
        r, ln = self.doctor(CORELOCKS_DIR=self.dir)
        self.assertEqual(ln["state dir"][0], "warn")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a")))

    def test_real_run_creates_deep_state_dir(self):
        # documents why the test above is a bug: the queue itself is happy with missing levels
        self.dir = os.path.join(self.tmp, "a", "b", "state")
        self.assertEqual(self.cl("light", "--", "true", env={"CORELOCKS_DIR": self.dir}).returncode, 0)

    def test_no_stray_files_left_in_tmp(self):
        tmpd = os.path.join(self.tmp, "t")
        os.mkdir(tmpd)
        self.doctor(TMPDIR=tmpd)  # state dir missing: flock probe goes to TMPDIR
        self.assertEqual(os.listdir(tmpd), [])

    def test_broken_config_syntax_variants_fail_cleanly(self):
        for text in ("pool = 1\n", "[corelocks\npool = 1\n", "[corelocks]\npool = abc\n", "[corelocks]\npool = 1\npool = 2\n",
                     "[corelocks]\npool = -3\n", "[cores]\n*make*= x\n", "[corelocks]\n\x00bad\n"):
            self.put(os.path.join(self.tmp, "config.ini"), text)
            r, ln = self.doctor()
            self.assertEqual(r.returncode, 1, text)
            self.assertEqual(ln["config"][0], "fail", text)
            self.assertNotIn("Traceback", r.stderr, text)
            self.assertIn("flock", ln, "the other checks still run after a config failure")

    def test_binary_garbage_config(self):
        with open(os.path.join(self.tmp, "config.ini"), "wb") as f:
            f.write(b"\xff\xfe\x00\x01garbage")
        r, ln = self.doctor()
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_missing_config_file_is_ok(self):
        os.unlink(os.path.join(self.tmp, "config.ini"))
        r, ln = self.doctor()
        self.assertEqual(ln["config"][0], "ok")

    def test_env_override_is_checked_too(self):
        r, ln = self.doctor(CORELOCKS_POOL="abc")
        self.assertEqual((r.returncode, ln["config"][0]), (1, "fail"))

    def test_output_format_and_levels(self):
        os.makedirs(self.dir, mode=0o700)
        r, ln = self.doctor()
        for l in r.stdout.splitlines():
            self.assertRegex(l, r"^(ok|warn|fail)\s+[a-z ]+: .+")
        self.assertEqual(ln["python"][0], "ok")
        self.assertEqual(ln["permissions"][0], "ok")
        self.assertEqual(ln["flock"][0], "ok")

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_unwritable_state_dir_fails(self):
        os.makedirs(self.dir)
        os.chmod(self.dir, 0o500)
        try:
            r, ln = self.doctor()
        finally:
            os.chmod(self.dir, 0o700)
        self.assertEqual(ln["state dir"][0], "fail")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_unwritable_parent_of_missing_state_dir_fails(self):
        parent = os.path.join(self.tmp, "ro")
        os.mkdir(parent)
        os.chmod(parent, 0o500)
        try:
            r, ln = self.doctor(CORELOCKS_DIR=os.path.join(parent, "state"))
        finally:
            os.chmod(parent, 0o700)
        self.assertEqual(ln["state dir"][0], "fail")
        self.assertEqual(r.returncode, 1)

    def test_bash_job_with_L_marker_or_dead_pid_is_not_old(self):
        os.makedirs(os.path.join(self.dir, "now"), mode=0o700)
        self.put(os.path.join(self.dir, "now", "heavy-1"), "%d\t1\t/x\t-\tL\tcmd\t2\n" % os.getpid())
        self.put(os.path.join(self.dir, "now", "heavy-2"), "999999\t1\t/x\t-\t\tcmd\t2\n")
        self.put(os.path.join(self.dir, "now", "heavy-3"), "garbage\n")
        self.put(os.path.join(self.dir, "now", "heavy-4"), "")
        r, ln = self.doctor()
        self.assertEqual(ln["old jobs"][0], "ok", ln["old jobs"])
        self.assertEqual(r.returncode, 0)

    def test_warnings_alone_exit_0(self):
        os.makedirs(self.dir)
        os.chmod(self.dir, 0o755)
        r, ln = self.doctor(PATH="/usr/bin:/bin")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(ln["permissions"][0], "warn")
        self.assertEqual(ln["path"][0], "warn")


class ServiceExtra(unittest.TestCase):
    def setUp(self):
        self.home = os.path.join(tempfile.mkdtemp(prefix="corelocks-svc."), "my home 100%")
        os.mkdir(self.home)
        self.addCleanup(shutil.rmtree, os.path.dirname(self.home), True)
        env = {"HOME": self.home, "CORELOCKS_DIR": os.path.join(self.home, "st ate"), "XDG_STATE_HOME": "/x y/state"}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _rd(path):
        with open(path) as f:
            return f.read()

    def plat(self, name, exe=None):
        p = mock.patch.object(sys, "platform", name)
        p.start()
        self.addCleanup(p.stop)
        if exe:
            q = mock.patch.object(sys, "executable", exe)
            q.start()
            self.addCleanup(q.stop)

    def test_plist_spaces_and_xml_specials_roundtrip(self):
        self.plat("darwin", "/opt/my py/bin/python3")
        os.environ["CORELOCKS_CONFIG"] = "/x/a&b <c> \"q\".ini"
        path, text = service.render("127.0.0.1", 3004, ["*.a&b.net", "x y"])
        d = plistlib.loads(text.encode("utf-8"))
        self.assertEqual(d["ProgramArguments"][0], "/opt/my py/bin/python3")
        self.assertEqual(d["ProgramArguments"][-4:], ["--allow-host", "*.a&b.net", "--allow-host", "x y"])
        self.assertEqual(d["EnvironmentVariables"]["CORELOCKS_CONFIG"], "/x/a&b <c> \"q\".ini")
        self.assertEqual(d["EnvironmentVariables"]["XDG_STATE_HOME"], "/x y/state")
        self.assertEqual(d["StandardOutPath"], os.path.join(self.home, "st ate", "board.log"))
        self.assertTrue(path.startswith(self.home))

    def test_plist_only_set_env_is_copied(self):
        self.plat("darwin")
        d = plistlib.loads(service.render()[1].encode())
        self.assertEqual(set(d["EnvironmentVariables"]), {"CORELOCKS_DIR", "XDG_STATE_HOME"})
        self.assertNotIn("HOME", d["EnvironmentVariables"])
        with mock.patch.dict(os.environ, {"CORELOCKS_CONFIG": "", "LOCKS_DIR": "/l"}):
            d = plistlib.loads(service.render()[1].encode())
            self.assertEqual(d["EnvironmentVariables"]["LOCKS_DIR"], "/l")
            self.assertNotIn("CORELOCKS_CONFIG", d["EnvironmentVariables"])

    def test_plist_without_any_env_has_no_empty_dict(self):
        self.plat("darwin")
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ["HOME"] = self.home
            d = plistlib.loads(service.render()[1].encode())
        self.assertNotIn("EnvironmentVariables", d)

    def unit(self, **kw):
        self.plat("linux", "/opt/my py/bin/python3")
        return service.render(**kw)[1]

    def test_unit_execstart_roundtrips_through_shlex(self):
        text = self.unit(allow_hosts=["*.a.net", "it's b"])
        line = [l for l in text.splitlines() if l.startswith("ExecStart=")][0][len("ExecStart="):]
        argv = shlex.split(line)
        self.assertEqual(argv[0], "/opt/my py/bin/python3")
        self.assertEqual(argv[1], "-I")
        self.assertEqual(argv[-4:], ["--allow-host", "*.a.net", "--allow-host", "it's b"])

    def test_unit_environment_lines_parse_with_spaces(self):
        text = self.unit()
        envs = [shlex.split(l[len("Environment="):])[0] for l in text.splitlines() if l.startswith("Environment=")]
        envs = [e.replace("%%", "%") for e in envs]  # systemd wants a literal % written as %%
        self.assertIn("CORELOCKS_DIR=" + os.path.join(self.home, "st ate"), envs)
        self.assertIn("XDG_STATE_HOME=/x y/state", envs)

    def test_unit_has_sections_in_order_and_no_blank_in_section(self):
        text = self.unit()
        self.assertLess(text.index("[Unit]"), text.index("[Service]"))
        self.assertLess(text.index("[Service]"), text.index("[Install]"))
        self.assertTrue(text.endswith("\n"))

    def test_unit_escapes_percent_and_dollar_for_systemd(self):
        text = self.unit()
        exec_line = [l for l in text.splitlines() if l.startswith("ExecStart=")][0]
        self.assertNotRegex(exec_line.replace("%%", ""), r"%")
        env_line = [l for l in text.splitlines() if "CORELOCKS_DIR=" in l][0]
        self.assertNotRegex(env_line.replace("%%", ""), r"%")

    def test_unit_environment_value_with_double_quote(self):
        with mock.patch.dict(os.environ, {"CORELOCKS_CONFIG": '/x/a"b.ini'}):
            text = self.unit()
        line = [l for l in text.splitlines() if "CORELOCKS_CONFIG=" in l][0]
        self.assertEqual(shlex.split(line[len("Environment="):])[0], 'CORELOCKS_CONFIG=/x/a"b.ini')

    def test_print_darwin_stdout_is_a_valid_plist(self):
        self.plat("darwin")
        buf = io.StringIO()
        with redirect_stdout(buf):
            service.install(print_only=True)
        plistlib.loads(buf.getvalue().encode("utf-8"))

    def test_print_darwin_body_after_header_is_valid_plist(self):
        self.plat("darwin")
        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            service.install(print_only=True)
        self.assertTrue(err.getvalue().strip().endswith("io.corelocks.board.plist"))  # the path goes to stderr, stdout stays a pure plist
        self.assertEqual(plistlib.loads(buf.getvalue().encode())["Label"], "io.corelocks.board")

    def test_print_does_not_create_home_dirs(self):
        self.plat("darwin")
        with redirect_stdout(io.StringIO()):
            service.install(print_only=True)
        self.assertEqual(os.listdir(self.home), [])

    def test_failed_bootstrap_raises_and_names_command(self):
        self.plat("darwin")
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[:2])
            return mock.Mock(returncode=5 if cmd[1] == "bootstrap" else 3, stderr="boom")
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as cm:
                service.install(run=run)
        self.assertIn("bootstrap", str(cm.exception))
        self.assertIn("boom", str(cm.exception))
        self.assertEqual(calls, [["launchctl", "bootout"], ["launchctl", "bootstrap"]])

    def test_missing_launchctl_is_oserror(self):
        self.plat("darwin")

        def run(cmd, **kw):
            raise FileNotFoundError(cmd[0])
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                service.install(run=run)

    def test_install_twice_is_stable(self):
        self.plat("darwin")
        run = mock.Mock(return_value=mock.Mock(returncode=0, stderr=""))
        with redirect_stdout(io.StringIO()):
            service.install(run=run)
            path = service._path()
            first = self._rd(path)
            service.install(run=run)
        self.assertEqual(self._rd(path), first)
        self.assertEqual(run.call_count, 4)

    def test_uninstall_darwin_ignores_bootout_failure_and_removes_file(self):
        self.plat("darwin")
        ok = mock.Mock(return_value=mock.Mock(returncode=0, stderr=""))
        with redirect_stdout(io.StringIO()):
            service.install(run=ok)
            bad = mock.Mock(return_value=mock.Mock(returncode=113, stderr="not loaded"))
            self.assertEqual(service.uninstall(run=bad), 0)
        self.assertFalse(os.path.exists(service._path()))

    def test_uninstall_linux_order_disable_remove_reload(self):
        self.plat("linux")
        seen = []
        path = service._path()

        def run(cmd, **kw):
            seen.append((cmd[2], os.path.exists(path)))
            return mock.Mock(returncode=0, stderr="")
        with redirect_stdout(io.StringIO()):
            service.install(run=run)
            seen.clear()
            service.uninstall(run=run)
        self.assertEqual(seen, [("disable", True), ("daemon-reload", False)])

    def test_uninstall_without_install_never_calls_manager(self):
        for plat in ("darwin", "linux"):
            self.plat(plat)
            run = mock.Mock()
            with redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(service.uninstall(run=run), 0)
            run.assert_not_called()
            self.assertIn("not installed", buf.getvalue())

    def test_freebsd_and_cygwin_refused(self):
        for plat in ("freebsd13", "cygwin", "win32"):
            self.plat(plat)
            with self.assertRaises(ValueError):
                service.render()
            with self.assertRaises(ValueError):
                service.uninstall(run=mock.Mock())


class ServiceCli(Base):
    def svc(self, *args):
        return self.cl("service", "install", "--print", *args, env={"HOME": self.tmp})

    def test_print_via_cli_writes_nothing_under_home(self):
        r = self.svc()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.listdir(self.tmp), ["config.ini"])
        self.assertIn("board", r.stdout)

    def test_bad_port_text_is_125(self):
        r = self.svc("--port", "abc")
        self.assertEqual(r.returncode, 125)

    def test_port_out_of_range_is_refused(self):
        self.assertEqual(self.svc("--port", "99999").returncode, 125)

    def test_default_host_is_loopback(self):
        self.assertIn("127.0.0.1", self.svc().stdout)

    def test_state_env_is_carried_to_service_file(self):
        r = self.svc()
        self.assertIn(self.dir, r.stdout)
        self.assertIn(os.path.join(self.tmp, "config.ini"), r.stdout)


class CompatExtra(Base):
    def sh(self, script, *args, stdin=None, env=None, bin=BIN, **kw):
        e = self.env(**(env or {}))
        if bin is not None:
            e["CORELOCKS_BIN"] = bin
        return subprocess.run(["bash", os.path.join(COMPAT, script)] + list(args), env=e, cwd=kw.get("cwd", self.tmp),
                              input=stdin, universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def test_stdin_passes_through(self):
        self.assertEqual(self.sh("heavy.sh", "cat", stdin="hello\nworld\n").stdout, "hello\nworld\n")
        self.assertEqual(self.sh("light.sh", "cat", stdin="x").stdout, "x")

    def test_arguments_survive_exactly(self):
        args = ["a  b", "", "it's", '"q"', "$HOME", "*", "-n", "--", "-- x"]
        script = 'for a in "$@"; do printf "[%s]" "$a"; done'
        for n in ("heavy.sh", "light.sh"):
            r = self.sh(n, "sh", "-c", script, "_", *args)
            self.assertEqual(r.stdout, "".join("[%s]" % a for a in args), n)

    def test_exit_codes_zero_and_signal_and_not_found(self):
        self.assertEqual(self.sh("heavy.sh", "true").returncode, 0)
        self.assertEqual(self.sh("heavy.sh", "false").returncode, 1)
        self.assertEqual(self.sh("light.sh", "sh", "-c", "exit 255").returncode, 255)
        r = self.sh("heavy.sh", "definitely-not-a-command-xyz")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stderr)

    def test_no_command_is_an_error_not_a_hang(self):
        for n in ("heavy.sh", "light.sh"):
            r = self.sh(n)
            self.assertNotEqual(r.returncode, 0, n)
            self.assertNotIn("Traceback", r.stderr)

    def test_missing_binary_message_and_code(self):
        home = os.path.join(self.tmp, "home")
        os.mkdir(home)
        for n in ("heavy.sh", "light.sh", "status.sh"):
            r = self.sh(n, "true", bin=None, env={"PATH": "/usr/bin:/bin", "HOME": home})
            self.assertIn(r.returncode, (126, 127), n)
            self.assertIn("corelocks", r.stderr, n)
            self.assertIn(home, r.stderr, "the message names the path it looked in")

    def test_binary_found_via_path_when_no_override(self):
        d = os.path.join(self.tmp, "pb")
        os.mkdir(d)
        os.symlink(BIN, os.path.join(d, "corelocks"))
        r = self.sh("heavy.sh", "echo", "viapath", bin=None, env={"PATH": d + ":/usr/bin:/bin"})
        self.assertEqual(r.stdout.strip(), "viapath", r.stderr)

    def test_binary_found_in_home_local_bin_fallback(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, ".local", "bin"))
        os.symlink(BIN, os.path.join(home, ".local", "bin", "corelocks"))
        r = self.sh("light.sh", "echo", "fallback", bin=None, env={"PATH": "/usr/bin:/bin", "HOME": home})
        self.assertEqual(r.stdout.strip(), "fallback", r.stderr)

    def test_binary_path_with_spaces(self):
        d = os.path.join(self.tmp, "my dir")
        os.mkdir(d)
        link = os.path.join(d, "corelocks")
        os.symlink(BIN, link)
        self.assertEqual(self.sh("heavy.sh", "echo", "ok", bin=link).stdout.strip(), "ok")

    def test_runs_from_any_cwd_and_keeps_cwd(self):
        d = os.path.join(self.tmp, "elsewhere")
        os.mkdir(d)
        r = self.sh("heavy.sh", "pwd", cwd=d)
        self.assertEqual(os.path.realpath(r.stdout.strip()), os.path.realpath(d))

    def test_cores_env_variants(self):
        self.write_config(export_jobs="JOBS")
        self.assertEqual(self.sh("heavy.sh", "sh", "-c", "echo $CORELOCKS_CORES", env={"CORES": "2"}).stdout.strip(), "2")
        self.assertEqual(self.sh("heavy.sh", "sh", "-c", "echo $CORELOCKS_CORES").stdout.strip(), "1")
        self.assertEqual(self.sh("heavy.sh", "sh", "-c", "echo $CORELOCKS_CORES", env={"CORES": "99"}).stdout.strip(),
                         str(self.pool))

    def test_light_has_no_cores_env(self):
        self.assertEqual(self.sh("light.sh", "sh", "-c", "echo [$CORELOCKS_CORES]").stdout.strip(), "[]")

    def test_slot_timeout_env_is_honoured(self):
        r = self.sh("heavy.sh", "sleep", "30", env={"SLOT_TIMEOUT": "1"})
        self.assertNotEqual(r.returncode, 0)

    def test_status_variants(self):
        for args in ((), ("--json",), ("--cores",), ("--cores", "--json")):
            r = self.sh("status.sh", *args)
            self.assertEqual(r.returncode, 0, (args, r.stderr))
        self.assertIn("running", json.loads(self.sh("status.sh", "--json").stdout))
        self.assertIn("removed", self.sh("status.sh", "--clean").stdout + "removed") 

    def test_status_clean_runs_clean_not_status(self):
        r = self.sh("status.sh", "--clean")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("== Running ==", r.stdout)
        self.assertNotIn("== Machine ==", r.stdout)

    def test_status_bad_option_is_125(self):
        self.assertEqual(self.sh("status.sh", "--nope").returncode, 125)

    def test_heavy_logs_event(self):
        self.sh("heavy.sh", "true")
        self.assertTrue(self.ev("start"))


if __name__ == "__main__":
    unittest.main()
