#!/bin/bash
# Compatibility wrapper for the old bash light.sh: same call, now served by corelocks.
CL=${CORELOCKS_BIN:-$(command -v corelocks || echo "$HOME/.local/bin/corelocks")}
[ -x "$CL" ] || { echo "corelocks: $CL not found; run ./install.sh or set CORELOCKS_BIN" >&2; exit 127; }
exec "$CL" light -- "$@"
