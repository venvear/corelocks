"""events.jsonl (schema v1): one JSON object per line, ISO 8601 time with UTC offset, size-based rotation."""
import datetime
import fcntl
import json
import os
import re

_NAME = r"[A-Za-z0-9_.-]*(?:TOKEN|KEY|SECRET|PASS)[A-Za-z0-9_.-]*"
MASK = re.compile(r"(%s)=(\S+)" % _NAME, re.I)                  # NAME=value, --password=value
MASK_FLAG = re.compile(r"(?<!\S)(--?%s)(\s+)(?!-)\S+" % _NAME, re.I)  # --password value
MASK_BEARER = re.compile(r"\b(bearer|authorization:\s*basic)(\s+)\S+", re.I)
MASK_URL = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@", re.I)  # scheme://user:pass@host


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def mask(cmd):
    cmd = MASK.sub(r"\1=***", cmd)
    cmd = MASK_FLAG.sub(r"\1\2***", cmd)
    cmd = MASK_BEARER.sub(r"\1\2***", cmd)
    return MASK_URL.sub(r"\1***@", cmd)


_NUMS = re.compile(r"(?<!\S)(\d+)(?:\s+\d+){2,}\s+(\d+)(?!\S)")  # 4+ bare integers in a row (seed lists)


def cmd_text(argv, cfg, cut=True):
    if not cfg["log_cmd"]:
        return os.path.basename(argv[0])
    text = mask(" ".join(argv).replace("\t", " ").replace("\n", " "))
    text = _NUMS.sub(r"\1…\2", text)
    return text[:200] if cut else text  # seed lists collapse first: the 200 cut must not eat the script name


def short_cwd(path=None):
    p = path or os.getcwd()
    return os.path.basename(os.path.dirname(p)) + "/" + os.path.basename(p)


def _rotate(path, cfg):
    fd = os.open(os.path.join(os.path.dirname(path), ".log.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.getsize(path) <= cfg["log_max"]:  # somebody else rotated while we waited
            return
        for i in range(cfg["log_keep"], 1, -1):
            if os.path.exists("%s.%d" % (path, i - 1)):
                os.replace("%s.%d" % (path, i - 1), "%s.%d" % (path, i))
        os.replace(path, path + ".1")
    finally:
        os.close(fd)


def write(st_dir, cfg, ev, **fields):
    path = os.path.join(st_dir, "events.jsonl")
    line = json.dumps(dict(v=1, ts=now_iso(), ev=ev, **fields), ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())  # one write on an O_APPEND file: lines of concurrent writers do not interleave
    finally:
        os.close(fd)
    try:
        if os.path.getsize(path) > cfg["log_max"]:
            _rotate(path, cfg)
    except OSError:
        pass


def read(st_dir):
    """All events, oldest first, including rotated files."""
    base = os.path.join(st_dir, "events.jsonl")
    if not os.path.isdir(st_dir):
        return
    files = sorted((f for f in os.listdir(st_dir) if f.startswith("events.jsonl.")),
                   key=lambda f: -int(f.rsplit(".", 1)[1]) if f.rsplit(".", 1)[1].isdigit() else 0)
    for p in [os.path.join(st_dir, f) for f in files] + [base]:
        try:
            with open(p) as fh:
                for ln in fh:
                    try:
                        yield json.loads(ln)
                    except ValueError:
                        pass
        except OSError:
            pass


def convert_tsv(st_dir):
    """One-off import of the old bash-era journal.tsv (run records) and events.tsv (queue events) into events.jsonl.
    Old local times carry no zone; the machine's current zone is assumed. Returns the number of events written."""
    out = os.path.join(st_dir, "events.jsonl")
    if os.path.exists(out):
        raise ValueError("events.jsonl already exists; move it away first")

    def iso(s):
        return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").astimezone().isoformat(timespec="seconds")

    def num(s, f=int):
        try:
            return f(s)
        except ValueError:
            return None

    rows = []
    try:
        for ln in open(os.path.join(st_dir, "journal.tsv"), encoding="utf-8", errors="replace"):
            p = ln.rstrip("\n").split("\t") + [""] * 11
            kind = p[1].split("-")[0]
            rows.append(dict(v=1, ts=iso(p[0]), ev="end", id=p[1], kind=kind, cores=num(p[8]), cwd=p[6], cmd=mask(p[7]),
                             rc=num(p[4]), run_s=num(p[3]), wait_s=num(p[2]), cpu_used=num(p[9], float),
                             mem_peak_mb=num(p[10]), imported="journal.tsv"))
    except OSError:
        pass
    try:
        for ln in open(os.path.join(st_dir, "events.tsv"), encoding="utf-8", errors="replace"):
            p = ln.rstrip("\n").split("\t") + [""] * 8
            if p[1] != "end":  # run results come from journal.tsv
                rows.append(dict(v=1, ts=iso(p[0]), ev=p[1], id=p[2], kind=p[3], cores=num(p[4]), cwd=p[5],
                                 cmd=mask(p[6]), detail=p[7], imported="events.tsv"))
    except OSError:
        pass
    rows.sort(key=lambda r: r["ts"])
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(rows)
