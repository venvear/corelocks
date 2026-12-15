#!/bin/sh
# Install corelocks for the current user: link the command, create the state folder and a starter config.
set -eu

repo=$(cd "$(dirname "$0")" && pwd -P)

case $(uname -s 2>/dev/null) in
    Darwin|Linux) ;;
    *) echo "install: only macOS and Linux are supported (Windows is not)" >&2; exit 1 ;;
esac
command -v python3 >/dev/null 2>&1 || { echo "install: python3 not found" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "install: Python 3.9 or newer is required" >&2; exit 1; }

bindir="$HOME/.local/bin"
mkdir -p "$bindir"
ln -sfn "$repo/bin/corelocks" "$bindir/corelocks"
echo "linked $bindir/corelocks"

state=${CORELOCKS_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/corelocks}
mkdir -p "$state"
chmod 700 "$state"
echo "state folder $state"

conf=${CORELOCKS_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/corelocks/config.ini}
if [ -e "$conf" ]; then
    echo "config $conf kept"
else
    mkdir -p "$(dirname "$conf")"
    cp "$repo/config.example.ini" "$conf"
    chmod 600 "$conf"
    echo "config $conf created"
fi

case ":$PATH:" in
    *":$bindir:"*) ;;
    *) echo "note: $bindir is not in PATH; add it to your shell profile" ;;
esac
echo "Next: corelocks doctor; corelocks init --dir <project>; corelocks service install"
