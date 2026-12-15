"""`corelocks hook claude-code`: a PreToolUse hook that points the agent to the queue. Never fails the agent's command."""
import json
import os
import re
import shlex
from fnmatch import fnmatchcase

# Hints only: the user's [cores] table wins. Patterns match " <command> " like Config.cores_for.
BUILTIN = [("*xcodebuild *", 4), ("*gradle* *", 4), ("*gradlew *", 4), ("*cargo build*", 4), ("*cargo test*", 4),
           ("*make -j*", 4), ("*pytest -n *", 4), ("*godot* --headless*", 2), ("*swift build*", 4)]
QUEUED = re.compile(r"corelocks\s+(run|heavy|light)\b|\b(heavy|light)\.sh\b")
SHELLISH = re.compile(r"&&|\|\||;|\||>|<|\$\(|`|\n|^\s*[A-Za-z_]\w*=")
SKIP = ("sudo", "env", "time", "nice", "command")
SEPS = {";", "&&", "||", "|", "&"}
_PARSE_LIMIT = 20000


def _segments(command):
    """Commands of a shell line as 'exe args ' strings (exe lowercased, no path); [] when the quoting is not simple."""
    out = []
    command = command[:_PARSE_LIMIT]  # shortcut: shlex is quadratic on a huge token, so only the first 20 KB is parsed; raise if hints must see further
    try:
        for ln in command.split("\n"):
            lex = shlex.shlex(ln, posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            seg = []
            for w in list(lex) + [";"]:
                if w not in SEPS:
                    seg.append(w)
                    continue
                while seg and (re.match(r"[A-Za-z_]\w*=", seg[0]) or seg[0] in SKIP):
                    seg.pop(0)
                if seg:
                    out.append(os.path.basename(seg[0]).lower() + " " + " ".join(seg[1:]) + " ")
                seg = []
    except ValueError:
        return []
    return out


def match(command, cfg):
    """(cores, pattern) for a command that should be queued, else None. The user's [cores] patterns see the whole line,
    the built-in ones only the executable of each command segment."""
    if QUEUED.search(command):
        return None
    line = " " + command + " "
    for pat, n in cfg.cores_table:
        if fnmatchcase(line, pat):
            return n, pat
    for seg in _segments(command):
        for pat, n in BUILTIN:
            if fnmatchcase(seg, pat.lstrip("*")):
                return n, pat
    return None


def suggest(command, cores):
    if SHELLISH.search(command):
        return "corelocks run --cores %d -- sh -c %s" % (cores, shlex.quote(command))
    return "corelocks run --cores %d -- %s" % (cores, command)


def claude_code(stdin, stdout):
    try:
        from .config import Config
        data = json.load(stdin)
        if data.get("tool_name") != "Bash":
            return 0
        command = data["tool_input"]["command"]
        cfg = Config()
        hit = match(command, cfg)
        if not hit:
            return 0
        line = suggest(command, hit[0])
        out = {"hookEventName": "PreToolUse"}
        if cfg["strict"]:
            out.update(permissionDecision="deny",
                       permissionDecisionReason="Heavy command: run it through the corelocks queue instead: " + line)
        else:
            out["additionalContext"] = ("This command looks heavy and other agents share the machine. Next time queue it: "
                                        + line)
        stdout.write(json.dumps({"hookSpecificOutput": out}) + "\n")
    except Exception:  # the hook must never break the agent's Bash call
        pass
    return 0
