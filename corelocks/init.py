"""`corelocks init`: put the agent instructions block into AGENTS.md, CLAUDE.md, Cursor and Copilot files."""
import os
import subprocess

BEGIN = "<!-- corelocks:begin -->"
END = "<!-- corelocks:end -->"
FILES = {"agents_md": "AGENTS.md", "claude_md": "CLAUDE.md", "copilot": os.path.join(".github", "copilot-instructions.md"),
         "cursor": os.path.join(".cursor", "rules", "corelocks.mdc")}
CURSOR_HEAD = "---\ndescription: Run heavy commands through the corelocks queue\nalwaysApply: true\n---\n\n"


def block_text():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "integrations", "agents-block.md")
    with open(p, encoding="utf-8") as f:
        return "%s\n%s\n%s\n" % (BEGIN, f.read().strip("\n"), END)


def merge(old, block):
    """Replace the marked block in `old` or append it; ValueError on broken markers."""
    b, e = old.count(BEGIN), old.count(END)
    if b != e or b > 1:
        raise ValueError("broken corelocks markers (begin %d, end %d); fix the file by hand" % (b, e))
    eol = "\r\n" if "\r\n" in old else "\n"
    block = block.replace("\n", eol)
    if b == 0:
        return (old.rstrip("\r\n") + eol * 2 if old.strip() else "") + block
    i, j = old.index(BEGIN), old.index(END)
    if j < i:
        raise ValueError("broken corelocks markers (end before begin); fix the file by hand")
    return old[:i] + block.rstrip("\r\n") + old[j + len(END):]


def in_git(directory):
    try:
        r = subprocess.run(["git", "-C", directory, "rev-parse", "--is-inside-work-tree"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True)
        return r.returncode == 0 and r.stdout.strip() == "true"
    except OSError:
        return False


def run(directory, targets):
    """targets: keys of FILES. Returns [(path, 'created'|'updated'|'unchanged')]. Nothing is written if any file has broken markers."""
    block = block_text()
    plan = []
    for t in targets:
        path = os.path.join(directory, FILES[t])
        old = None
        if os.path.exists(path):
            with open(path, encoding="utf-8", newline="") as f:
                old = f.read()
        if t == "cursor":
            eol = "\r\n" if old and "\r\n" in old else "\n"
            new = (CURSOR_HEAD + block).replace("\n", eol)
        else:
            new = merge(old or "", block)
        plan.append((path, old, new))
    git = None
    out = []
    for path, old, new in plan:
        if old == new:
            out.append((path, "unchanged"))
            continue
        if old is not None:
            if git is None:
                git = in_git(directory)
            if not git:
                with open(path + ".bak", "w", encoding="utf-8", newline="") as f:
                    f.write(old)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        out.append((path, "created" if old is None else "updated"))
    return out
