"""Configuration: ~/.config/corelocks/config.ini, overridden by CORELOCKS_<KEY> env variables."""
import configparser
import os
import re

# Legacy bash-era variables, read as synonyms of the new keys.
LEGACY_ENV = {"CORES_MAX": "cores_max", "SLOT_POLL": "poll", "FAIR_AFTER": "fair_after", "LOG_MAX": "log_max",
              "ORPHAN_PATTERN": "orphan_pattern", "ORPHAN_MIN_AGE": "orphan_min_age", "POOL": "pool"}

DEFAULTS = {
    "pool": 0,                 # cores shared by heavy jobs; 0 = ncpu - 2 (at least 1)
    "cores_max": 6,            # one job never takes more than this
    "heavy_min_free_pct": 30,  # start a heavy job only while this much memory is free
    "light_slots": 4,
    "light_min_free_pct": 15,
    "timeout_heavy": "2h",
    "timeout_light": "40m",
    "poll": 3.0,               # seconds between queue polls
    "fair_after": 120,         # a job waiting this long cannot be overtaken by newer ones
    "nice": 10,
    "export_jobs": "",         # name of a variable that gets the job's core count (e.g. JOBS); empty = off
    "orphan_pattern": "",      # regex of processes `clean` may stop when orphaned (ppid 1); empty = off
    "orphan_min_age": 600,
    "log_cmd": True,           # false: log only the program name, not its arguments
    "log_max": 4 * 1024 * 1024,
    "log_keep": 2,             # rotated files kept next to the live one
    "start_gap": 20,           # seconds; see DESIGN.md "memory under the lock"
    "kill_grace": 30,          # seconds between TERM and KILL when a job is stopped
    "strict": False,           # hook: reject instead of remind
    "extra_process_pattern": "",  # board: regex over `ps` args (case-insensitive) counted as a gauge; empty = hidden
    "extra_process_label": "",    # board: label of that gauge; empty = show the pattern
    "adaptive": "observe",        # on | observe | off: admission by measured cores, see DESIGN.md "Adaptive cores"
    "overcommit": 2,           # cores a heavy job may be admitted beyond the pool
    "adapt_window": 60,        # seconds of samples whose average a running job is accounted by
    "adapt_warmup": 45,        # seconds in which a job is accounted by its estimate (or more if it already uses more)
    "adapt_headroom": 0.5,     # cores added to the measured value before rounding up
    "adapt_runs": 7,           # runs kept per command in profiles.json
    "adapt_min_runs": 3,       # runs needed before the profile replaces the order
    "adapt_min_run_s": 10,     # shorter runs are not recorded
    "adapt_env": "",           # names of env variables that belong in a profile key (e.g. "BOT, STRATEGY"); others are ignored
    "load_gate": True,         # wait while the whole machine is busier than pool + overcommit
    "metrics_interval": 10.0,     # board: seconds between machine snapshots (CPU, GPU, memory); 0 = do not collect
    "metrics_keep_days": 8,       # board: days the raw snapshots are kept (the hourly summaries stay forever)
}


def parse_duration(s):
    """'90', '90s', '40m', '2h', '1d' -> seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(s))
    if not m:
        raise ValueError("bad duration: %r" % (s,))
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def state_dir():
    d = os.environ.get("CORELOCKS_DIR") or os.environ.get("LOCKS_DIR")
    if d:
        return d
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "corelocks")


def config_path():
    p = os.environ.get("CORELOCKS_CONFIG")
    if p:
        return p
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "corelocks", "config.ini")


def _cast(default, raw):
    if isinstance(default, bool):
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(float(raw))
    if isinstance(default, float):
        return float(raw)
    return str(raw).strip()


class Config:
    def __init__(self, path=None):
        self.v = dict(DEFAULTS)
        self.cores_table = []  # [(glob, cores)] in file order
        self.pinned = set()    # patterns whose value ended with "!": adaptation leaves them alone
        cp = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        cp.optionxform = str  # patterns are case-sensitive
        cp.read(path or config_path())
        for k, raw in cp["corelocks"].items() if cp.has_section("corelocks") else []:
            if k not in DEFAULTS:
                raise ValueError("unknown config key: %s" % k)
            self.v[k] = _cast(DEFAULTS[k], raw)
        if cp.has_section("cores"):
            for k, v in cp["cores"].items():
                v = v.strip()
                self.cores_table.append((k.strip(), int(v.rstrip("!"))))
                if v.endswith("!"):
                    self.pinned.add(k.strip())
        for old, new in LEGACY_ENV.items():
            if old in os.environ:
                self.v[new] = _cast(DEFAULTS[new], os.environ[old])
        if "SLOT_TIMEOUT" in os.environ:
            self.v["timeout_heavy"] = self.v["timeout_light"] = os.environ["SLOT_TIMEOUT"]
        for k, d in DEFAULTS.items():
            if "CORELOCKS_" + k.upper() in os.environ:
                self.v[k] = _cast(d, os.environ["CORELOCKS_" + k.upper()])
        if not self.v["pool"]:
            from .procs import ncpu
            self.v["pool"] = max(1, ncpu() - 2)
        self.v["adaptive"] = self.v["adaptive"].lower()
        if self.v["adaptive"] not in ("on", "observe", "off"):
            raise ValueError("config: adaptive must be on, observe or off (got %s)" % self.v["adaptive"])
        if self.v["adapt_min_runs"] > self.v["adapt_runs"]:
            raise ValueError("config: adapt_min_runs must not exceed adapt_runs")
        for k, lo in (("overcommit", 0), ("adapt_window", 1), ("adapt_warmup", 0), ("adapt_headroom", 0),
                      ("adapt_runs", 1), ("adapt_min_runs", 1), ("adapt_min_run_s", 0), ("pool", 1), ("light_slots", 1), ("poll", 0.01), ("kill_grace", 0),
                      ("log_keep", 1), ("log_max", 1), ("metrics_keep_days", 1), ("metrics_interval", 0)):
            if self.v[k] < lo:
                raise ValueError("config: %s must be at least %s (got %s)" % (k, lo, self.v[k]))

    def __getitem__(self, k):
        return self.v[k]

    def cores_for(self, argv):
        """Cores for a heavy command: first matching [cores] pattern, else 1."""
        return self.table_match(argv)[0] or 1

    def table_match(self, argv):
        """(cores, pinned) of the first matching [cores] pattern, else (0, False)."""
        from fnmatch import fnmatchcase
        line = " " + " ".join(argv) + " "
        for pat, n in self.cores_table:
            if fnmatchcase(line, pat):
                return n, pat in self.pinned
        return 0, False
