"""corelocks command line."""
import argparse
import configparser
import json
import os
import sys
import time

from . import __version__, journal, pool, procs, runner
from .config import Config, state_dir


class Parser(argparse.ArgumentParser):
    def error(self, message):  # exit code 125 is "corelocks itself failed"; the command's codes stay untouched
        self.print_usage(sys.stderr)
        print("corelocks: " + message, file=sys.stderr)
        sys.exit(125)


def build():
    p = Parser(prog="corelocks", description="Queue heavy commands by CPU cores and free memory.")
    p.add_argument("--version", action="version", version="corelocks " + __version__)
    sub = p.add_subparsers(dest="cmd", parser_class=Parser)
    for name, helptext in (("run", "run a command with an explicit core count"),
                           ("heavy", "run a command; cores come from the [cores] table"),
                           ("light", "run a command in one of the light places")):
        s = sub.add_parser(name, help=helptext, usage="corelocks %s [options] -- command ..." % name)
        s.add_argument("--timeout", help="time limit, e.g. 90m, 2h (default from config)")
        if name != "light":
            s.add_argument("--cores", type=int, help="cores to take (default: [cores] table, else 1)")
            s.add_argument("--mem-max", type=int, default=0, metavar="MB",
                           help="stop the command when its process tree exceeds this many MB (default: off)")
    s = sub.add_parser("status", help="who runs, who waits, how loaded the machine is")
    s.add_argument("--json", action="store_true")
    s.add_argument("--cores", action="store_true", help="cores actually used per command, from the journal")
    s = sub.add_parser("profiles", help="command profiles: estimate and recent runs used for admission")
    s.add_argument("--json", action="store_true")
    s.add_argument("--rebuild", action="store_true", help="rebuild profiles.json from the journal")
    sub.add_parser("clean", help="remove dead entries and stop orphans matching orphan_pattern")
    s = sub.add_parser("log", help="show recent events")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--json", action="store_true")
    sub.add_parser("import-tsv", help="convert the old journal.tsv/events.tsv in the state dir to events.jsonl")
    s = sub.add_parser("board", help="serve the read-only web dashboard")
    s.add_argument("--port", type=int, default=3004)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--allow-host", action="append", default=[], metavar="GLOB",
                   help="also accept this Host header, e.g. '*.example.net' (repeatable)")
    s.add_argument("--metrics-dir", help="where machine snapshots and hourly summaries go (default: <state>/metrics)")
    s = sub.add_parser("init", help="add the corelocks instructions to AGENTS.md, CLAUDE.md, Cursor or Copilot files")
    s.add_argument("--agents-md", action="store_true", help="AGENTS.md (default with --claude-md)")
    s.add_argument("--claude-md", action="store_true", help="CLAUDE.md (default with --agents-md)")
    s.add_argument("--cursor", action="store_true", help=".cursor/rules/corelocks.mdc")
    s.add_argument("--copilot", action="store_true", help=".github/copilot-instructions.md")
    s.add_argument("--dir", default=".", help="project directory (default: current)")
    s = sub.add_parser("hook", help="agent hook (reads the hook JSON on stdin)")
    s.add_argument("agent", choices=["claude-code"])
    sub.add_parser("doctor", help="check the install and the environment")
    s = sub.add_parser("service", help="run the dashboard at login (launchd or systemd user unit)")
    s.add_argument("action", choices=["install", "uninstall"])
    s.add_argument("--port", type=int, default=3004)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--allow-host", action="append", default=[], help="extra Host header pattern, e.g. '*.example.net'")
    s.add_argument("--print", action="store_true", help="print the service file instead of installing it")
    return p


def _check_port(port, lowest=1):
    if not lowest <= port <= 65535:
        raise ValueError("--port must be an integer from %d to 65535, got %d" % (lowest, port))


def split_cmd(argv):
    """(options, command). `heavy`/`light` followed by a word that is not an option take the whole rest as the
    command, even if it contains `--` (godot ... -- --tour). Otherwise the command starts after the first `--`."""
    if argv[:1] in (["heavy"], ["light"]) and len(argv) > 1 and not argv[1].startswith("-"):
        return argv[:1], argv[1:]
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, []


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    opts, command = split_cmd(argv)
    p = build()
    a = p.parse_args(opts)
    os.umask(0o077)
    if a.cmd == "hook":  # never fails the agent's command; handles its own errors
        from . import hook
        return hook.claude_code(sys.stdin, sys.stdout)
    if a.cmd == "doctor":  # reports a broken config itself
        from . import doctor
        return doctor.run()
    try:
        if a.cmd == "init":
            from . import init
            t = [k for k in ("agents_md", "claude_md", "cursor", "copilot") if getattr(a, k)] or ["agents_md", "claude_md"]
            for path, what in init.run(os.path.abspath(a.dir), t):
                print("%-9s %s" % (what, path))
            return 0
        if a.cmd == "service":
            from . import service
            if a.action == "uninstall":
                return service.uninstall()
            _check_port(a.port)
            return service.install(a.host, a.port, a.allow_host, a.print)
        cfg, st = Config(), pool.State(state_dir())
        if a.cmd in ("run", "heavy", "light"):
            if not command:
                p.error("%s: a command is required (after --)" % a.cmd)
            if a.cmd == "light":
                cores = 0
            else:
                cores = a.cores or int(os.environ.get("CORES") or 0) or cfg.cores_for(command)
                if a.cmd == "run" and not a.cores:
                    p.error("run: --cores is required")
                cores = max(1, min(cores, cfg["cores_max"], cfg["pool"]))
            from .config import parse_duration
            return runner.run(cfg, st, "light" if a.cmd == "light" else "heavy", cores, command,
                              parse_duration(a.timeout) if a.timeout else None, getattr(a, "mem_max", 0))
        if a.cmd == "status":
            return status(cfg, st, a)
        if a.cmd == "profiles":
            return profiles(cfg, st, a)
        if a.cmd == "clean":
            st.ensure()
            for r in pool.clean(st):
                print("removed", r)
            if cfg["orphan_pattern"]:
                pids = procs.orphans(cfg["orphan_pattern"], cfg["orphan_min_age"])
                for pid in pids:
                    os.kill(pid, 15)
                print("stopped orphans: %s" % (" ".join(map(str, pids)) or "none"))
            return 0
        if a.cmd == "log":
            ev = list(journal.read(st.dir))[-a.n:]
            for e in ev:
                print(json.dumps(e, ensure_ascii=False) if a.json else "%s %-7s %-6s %s %s" % (
                    e.get("ts", "")[:19], e.get("ev"), e.get("id"), e.get("cwd", ""), e.get("cmd", "")))
            return 0
        if a.cmd == "import-tsv":
            print("imported %d events" % journal.convert_tsv(st.dir))
            return 0
        if a.cmd == "board":
            from . import board
            _check_port(a.port, 0)  # 0: any free port (tests, one-off runs)
            return board.serve(cfg, st.dir, a.host, a.port, a.allow_host, metrics_dir=a.metrics_dir)
        p.print_usage(sys.stderr)
        return 125
    except (ValueError, OSError, configparser.Error) as e:
        print("corelocks: %s" % e, file=sys.stderr)
        return 125


def _short(cmd, n=60):
    return cmd if len(cmd) <= n else cmd[:n - 1] + "…"


def _int(s):
    return int(s) if s.isdigit() else None


def profiles(cfg, st, a):
    from . import adapt
    st.ensure()
    if a.rebuild:
        lk = pool.flock_open(os.path.join(st.dir, ".profiles.lock"), timeout=10)
        try:
            adapt._save(st.dir, adapt.rebuild(cfg, st.dir))
        finally:
            if lk is not None:
                os.close(lk)
    rows = []
    for key, p in sorted(adapt.load(cfg, st.dir).items()):
        n, src = adapt.estimate(cfg, st.dir, key, 0, key.split())
        rows.append(dict(key=key, estimate=n if src != "order" else None, source=src, runs=p["runs"],
                         updated=p.get("updated")))
    rows += [dict(key=pat, estimate=n, source="pinned", runs=[], updated=None)
             for pat, n in cfg.cores_table if pat in cfg.pinned]
    if a.json:
        print(json.dumps(rows))
        return 0
    print("estimate  source          runs  command")
    for r in rows:
        print("%8s  %-14s  %4d  %s  %s" % (r["estimate"] or "-", r["source"], len(r["runs"]), r["key"], r["runs"]))
    return 0


def status(cfg, st, a):
    st.ensure()
    now = time.time()
    run = pool.running(st)
    jobs = []
    for r in run:
        top = r.get("cmdpid") or r["pid"]  # the command itself when the wrapper is gone
        cpu, mem = procs.usage(procs.tree(top)) if top else (0, 0)
        acc = r["observed"] if r["observed"] is not None else _int(r["cores"])
        if acc is None and r["kind"] == "heavy":
            acc = 2  # a bash-era record without a count
        jobs.append(dict(name=r["name"], kind=r["kind"], cores=r["ordered"] if r["cores"].isdigit() else None,
                         accounted=acc if r["kind"] == "heavy" else None,
                         elapsed_s=int(now - r["start"]), cpu_pct=int(cpu), mem_mb=mem, dir=r["dir"], cmd=r["cmd"]))
    wait = [dict(kind="heavy" if w["cores"].isdigit() else "light", cores=w["cores"], waited_s=int(now - w["since"]),
                 dir=w["dir"], cmd=w["cmd"]) for w in pool.waiting(st)]
    heavy = [j for j in jobs if j["kind"] == "heavy"]
    machine = dict(pool=cfg["pool"], cores_used=sum(j["accounted"] or 0 for j in heavy),
                   ordered_used=sum(j["cores"] or 0 for j in heavy), adaptive=cfg["adaptive"], light_used=len(pool.running(st, "light")),
                   light_slots=cfg["light_slots"], free_mem_pct=procs.free_pct(), load=round(procs.load_avg(), 1),
                   ncpu=procs.ncpu())
    if a.cores:
        stats = {}
        for e in journal.read(st.dir):
            if e.get("ev") == "end" and e.get("kind") == "heavy" and e.get("cpu_used") is not None:
                w = e["cmd"].split()
                key = " ".join(w[:3] if w[:1] and w[0] in ("bash", "python3", "env") else w[:2])
                s = stats.setdefault(key, dict(runs=0, cpu=0.0, ordered=[], peak=0))
                s["runs"] += 1
                s["cpu"] += e["cpu_used"]
                s["ordered"].append(e.get("cores"))
                s["peak"] = max(s["peak"], e.get("mem_peak_mb") or 0)
        if a.json:
            print(json.dumps(stats))
            return 0
        print("runs  avg cores  ordered  peak MB  command")
        for k, s in sorted(stats.items(), key=lambda kv: -kv[1]["cpu"] / kv[1]["runs"])[:30]:
            print("%4d  %9.1f  %7s  %7s  %s" % (s["runs"], s["cpu"] / s["runs"],
                                               max(set(s["ordered"]), key=s["ordered"].count), s["peak"] or "-", k))
        return 0
    if a.json:
        print(json.dumps(dict(running=jobs, waiting=wait, machine=machine)))
        return 0
    print("== Running ==")
    for j in jobs:
        print("%s%s  %dm%02ds  cpu %d%%  mem %d MB  %s  %s" % (
            j["kind"], (" x%d" % j["cores"] if j["accounted"] == j["cores"] else " x%d/%d" % (j["accounted"], j["cores"])) if j["cores"] else "", j["elapsed_s"] // 60, j["elapsed_s"] % 60,
            j["cpu_pct"], j["mem_mb"], j["dir"], _short(j["cmd"])))
    print("== Waiting ==")
    for w in wait:
        print("%dm%02ds  %s%s  %s  %s" % (w["waited_s"] // 60, w["waited_s"] % 60, w["kind"],
                                        " x%s" % w["cores"] if w["cores"].isdigit() else "", "/".join(w["dir"].rstrip("/").split("/")[-2:]), _short(w["cmd"])))
    m = machine
    print("== Machine ==\ncores in use: %d of %d (heavy pool, accounted; %d ordered);  light places: %d of %d\nfree memory: %d%%;  load: %.1f on %d cpus"
          % (m["cores_used"], m["pool"], m["ordered_used"], m["light_used"], m["light_slots"], m["free_mem_pct"], m["load"], m["ncpu"]))
    return 0
