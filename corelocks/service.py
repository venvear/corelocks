"""`corelocks service`: run the dashboard (`corelocks board`) at login as a launchd agent (macOS) or systemd user unit (Linux)."""
import os
import plistlib
import shlex
import subprocess
import sys

from .config import state_dir

ENV_KEYS = ("CORELOCKS_DIR", "CORELOCKS_CONFIG", "LOCKS_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME")
LABEL = "io.corelocks.board"
UNIT = "corelocks-board.service"


def _bin():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "corelocks")


def _argv(host, port, allow_hosts):
    a = [sys.executable, "-I", _bin(), "board", "--host", host, "--port", str(port)]
    for h in allow_hosts:
        a += ["--allow-host", h]
    return a


def _env():
    return {k: os.environ[k] for k in ENV_KEYS if os.environ.get(k)}


def _path():
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "LaunchAgents", LABEL + ".plist")
    if sys.platform.startswith("linux"):
        return os.path.join(home, ".config", "systemd", "user", UNIT)
    raise ValueError("service: unsupported platform %s (macOS and Linux only)" % sys.platform)


def _unit_esc(v):
    """systemd expands %specifiers and $VARS in ExecStart and Environment."""
    return v.replace("%", "%%").replace("$", "$$")


def _env_quote(k, v):
    return 'Environment="%s=%s"' % (k, _unit_esc(v).replace("\\", "\\\\").replace('"', '\\"'))


def render(host="127.0.0.1", port=3004, allow_hosts=()):
    """(path, text) of the service file."""
    path, argv, env = _path(), _argv(host, port, allow_hosts), _env()
    if sys.platform == "darwin":
        d = dict(Label=LABEL, ProgramArguments=argv, RunAtLoad=True, KeepAlive=True, ThrottleInterval=30,
                 StandardOutPath=os.path.join(state_dir(), "board.log"),
                 StandardErrorPath=os.path.join(state_dir(), "board.log"))
        if env:
            d["EnvironmentVariables"] = env
        return path, plistlib.dumps(d).decode("utf-8")
    lines = ["[Unit]", "Description=corelocks dashboard", "", "[Service]",
             "ExecStart=" + " ".join(_unit_esc(shlex.quote(a)) for a in argv), "Restart=always", "RestartSec=30"]
    lines += [_env_quote(k, v) for k, v in env.items()]
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    return path, "\n".join(lines)


def _call(run, *cmd, check=True):
    r = run(list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if check and r.returncode:
        raise ValueError("%s failed: %s" % (" ".join(cmd[:3]), (r.stderr or "").strip()))


def install(host="127.0.0.1", port=3004, allow_hosts=(), print_only=False, run=subprocess.run):
    path, text = render(host, port, allow_hosts)
    if print_only:
        print(path, file=sys.stderr)
        print(text, end="" if text.endswith("\n") else "\n")
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if sys.platform == "darwin":
        target = "gui/%d" % os.getuid()
        _call(run, "launchctl", "bootout", target, path, check=False)
        _call(run, "launchctl", "bootstrap", target, path)
    else:
        _call(run, "systemctl", "--user", "daemon-reload")
        _call(run, "systemctl", "--user", "enable", "--now", UNIT)
    print("installed %s (dashboard on http://%s:%d/)" % (path, host, port))
    return 0


def uninstall(run=subprocess.run):
    path = _path()
    if not os.path.exists(path):
        print("not installed: %s" % path)
        return 0
    if sys.platform == "darwin":
        _call(run, "launchctl", "bootout", "gui/%d" % os.getuid(), path, check=False)
    else:
        _call(run, "systemctl", "--user", "disable", "--now", UNIT, check=False)
    os.unlink(path)
    if sys.platform != "darwin":
        _call(run, "systemctl", "--user", "daemon-reload", check=False)
    print("removed %s" % path)
    return 0
