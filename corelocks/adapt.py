"""Adaptive cores: command profiles (profiles.json), the estimate used for admission, and live accounting of a
running job. See docs/DESIGN.md "Adaptive cores"."""
import collections
import json
import math
import os
import re
import time

from . import journal, pool

_INTERP = re.compile(r"(?:python|bash|sh|zsh|env)[\d.]*$")
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_SECRET = re.compile(journal._NAME, re.I)  # a variable the journal would mask never enters a key
_ID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f-]{8,}$")  # simulator / device ids


def _is_script(w):
    return "tools/" in w or w.rstrip(";").endswith((".sh", ".py"))


def _keep(a, script):
    """A positional argument that says what the command does (not a path, shell expression, and, for a real script,
    not a number or an id: seeds, ports, simulator ids change on every run)."""
    return not (re.search(r"[/$\"'`;*]", a) or a.startswith("-") or (script and (a.isdigit() or _ID.match(a))))


def env_names(cfg):
    """The variable names `adapt_env` allows into a profile key."""
    return tuple(cfg["adapt_env"].replace(",", " ").split())


def cmd_key(cmd, env=()):
    """Profile key of a command (argv or its masked text): the script (the first word with `tools/` or ending in
    .sh/.py, from `tools/` on, else its basename), the env assignments before it whose NAME is in `env` (simple
    values only, never a secret-looking name), up to two positional arguments (no paths, numbers, ids, shell
    expressions) and the sorted `--flags` without values."""
    w = (cmd if isinstance(cmd, str) else " ".join(cmd)).split()
    i = next((n for n, x in enumerate(w) if not _ASSIGN.match(x)
              and _is_script(x)), None)
    script_found = i is not None
    if i is None:  # no script: skip interpreters and their flags, take the first word
        i = 0
        while i < len(w) and (_ASSIGN.match(w[i]) or w[i].startswith("-") or _INTERP.match(os.path.basename(w[i]))):
            i += 1
        if i >= len(w):
            return ""
    pre = [a for a in w[:i] if _ASSIGN.match(a) and a.split("=")[0] in env and not _SECRET.fullmatch(a.split("=")[0])
           and re.fullmatch(r"\w+=[\w.-]+", a)]
    script = w[i].rstrip(";")
    m = re.search(r"(?:^|/)(tools/.*)", script)
    script = m.group(1) if m else os.path.basename(script)
    rest = w[i + 1:]
    pos = pre + [a for a in rest if _keep(a, script_found) and "=" not in a][:2]
    flags = sorted({a.split("=")[0] for a in rest if a.startswith("--")})
    return " ".join([script] + pos + flags)[:200].rstrip()  # one huge argument or many flags must not bloat every event


def _path(st_dir):
    return os.path.join(st_dir, "profiles.json")


def _used(e):
    """The value a finished run adds to its profile: the mean of its live samples (a ps snapshot misses short-lived
    processes, so never less than the rusage average); None for runs without accounting. Not the accounted average:
    that one already carries the headroom and the rounding up, and the next run would add them a second time. Runs
    logged before `use_avg` existed have only `acc_avg`."""
    if e.get("acc_avg") is None:
        return None
    return max(e["acc_avg"] if e.get("use_avg") is None else e["use_avg"], e.get("cpu_used") or 0)


def rebuild(cfg, st_dir):
    """Profiles from the journal (`end` events, imported ones too)."""
    out = {}
    for e in journal.read(st_dir):
        if e.get("ev") == "end" and e.get("kind") == "heavy" and e.get("rc") == 0 and _used(e) is not None \
                and (e.get("run_s") or 0) >= cfg["adapt_min_run_s"] and e.get("cmd"):
            p = out.setdefault(e.get("key") or cmd_key(e["cmd"], env_names(cfg)), dict(runs=[], updated=0))
            p["runs"] = (p["runs"] + [_used(e)])[-cfg["adapt_runs"]:]
    for p in out.values():
        p["updated"] = time.time()
    out.pop("", None)
    return out


def _save(st_dir, prof):
    tmp = _path(st_dir) + ".tmp%d" % os.getpid()
    with open(tmp, "w") as fh:
        json.dump(prof, fh, separators=(",", ":"))
    os.replace(tmp, _path(st_dir))


def _read(st_dir):
    try:
        with open(_path(st_dir)) as fh:
            d = json.load(fh)
        if isinstance(d, dict) and all(isinstance(v, dict) and isinstance(v.get("runs"), list) for v in d.values()):
            return d
    except (OSError, ValueError):
        pass
    return None  # missing or broken


def load(cfg, st_dir):
    """The profiles; a missing or broken file is rebuilt from the journal (and saved under the lock, best effort)."""
    d = _read(st_dir)
    if d is None:
        lk = pool.flock_open(os.path.join(st_dir, ".profiles.lock"), timeout=10)
        try:
            d = _read(st_dir)
            if d is None:
                d = rebuild(cfg, st_dir)
                _save(st_dir, d)
        except OSError:
            d = d or {}
        finally:
            if lk is not None:
                os.close(lk)
    return d


def record(cfg, st_dir, key, used, run_s, rc):
    """Add a finished run to its profile (rc 0 and long enough only), under .profiles.lock."""
    if rc != 0 or not key or run_s < cfg["adapt_min_run_s"]:
        return
    lk = pool.flock_open(os.path.join(st_dir, ".profiles.lock"), timeout=10)
    if lk is None:
        return
    try:
        d = _read(st_dir)
        if d is None:
            d = rebuild(cfg, st_dir)
        p = d.setdefault(key, dict(runs=[], updated=0))
        p["runs"] = (p["runs"] + [used])[-cfg["adapt_runs"]:]
        p["updated"] = time.time()
        old = time.time() - 30 * 86400  # prune: not updated for 30 days, at most 500 keys (the oldest go)
        d = dict(sorted(((k, v) for k, v in d.items() if (v.get("updated") or 0) >= old),
                        key=lambda kv: -(kv[1].get("updated") or 0))[:500])
        _save(st_dir, d)
    except OSError:
        pass
    finally:
        os.close(lk)


def p75(runs):
    s = sorted(runs)
    return s[int(0.75 * (len(s) - 1))]  # 7 runs: the 5th smallest, so two outliers do not move it


def _parent(k, level):
    """A stored key reduced to a parent level: 1 = without env assignments, 2 = the script only."""
    w = k.split()
    return " ".join(w[:1] if level == 2 else [x for x in w if not _ASSIGN.match(x)])


def estimate(cfg, st_dir, key, ordered, argv=()):
    """(cores, source) to account a new job by: pinned in [cores] ("pinned"), the profile ("profile"), the pooled runs
    of the key's parents with enough runs ("profile:parent": the same command with any env variables, then, for a
    script only, every use of the script), else the order."""
    n, pinned = cfg.table_match(list(argv))
    if pinned:
        return max(1, min(n, cfg["pool"])), "pinned"
    prof = load(cfg, st_dir)
    levels = [(0, "profile"), (1, "profile:parent")] + ([(2, "profile:parent")] if _is_script(key.split()[0] if key else "") else [])
    for level, src in levels:
        want = _parent(key, level) if level else key
        runs = [r for k, v in prof.items() if (_parent(k, level) if level else k) == want
                for r in v.get("runs", []) if isinstance(r, (int, float))]
        if len(runs) >= cfg["adapt_min_runs"]:
            return max(1, min(math.ceil(round(p75(runs) - 0.2, 6)), cfg["pool"])), src
    return ordered, "order"


class Account:
    """Live accounting of one running job: feed it the cores used now; `acc` is what the job counts as."""

    def __init__(self, cfg, est, pinned, t0):
        self.cfg, self.est, self.pinned, self.t0 = cfg, est, pinned, t0
        self.acc = est
        self.win = collections.deque()
        self.max, self.area, self.last = est, 0.0, t0
        self.sum, self.n = 0.0, 0  # live samples of the whole run
        self.evt = None  # (time, value) of the last `acc` event

    def _ceil(self, x):
        return int(math.ceil(round(x, 6)))

    def update(self, now, live):
        c = self.cfg
        self.area += self.acc * (now - self.last)
        self.last = now
        self.win.append((now, live))
        self.sum += live
        self.n += 1
        while self.win[0][0] < now - c["adapt_window"]:
            self.win.popleft()
        # the mean of the window: a burst of a few seconds must not count for a minute (the load gate guards the machine)
        need = self._ceil(sum(v for _, v in self.win) / len(self.win) + c["adapt_headroom"])
        if self.pinned or now - self.t0 < c["adapt_warmup"]:
            acc = max(self.est, need)
        else:
            acc = max(1, need)
        self.acc = min(acc, c["pool"], 99)
        self.max = max(self.max, self.acc)
        return self.acc

    def avg(self, now):
        self.area += self.acc * (now - self.last)
        self.last = now
        return round(self.area / max(now - self.t0, 1e-9), 2)

    def use(self):
        """Mean of the live samples, None when the run ended before the first one."""
        return round(self.sum / self.n, 2) if self.n else None
