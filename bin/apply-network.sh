#!/bin/bash
# Applies the network request the console staged in /run/vlaunch.
#
# This is the only thing the panel may run as root for networking, and it takes
# no arguments on purpose. Everything it acts on is read back from the staged
# file and validated again here, so nothing the panel sends can widen what this
# is able to do.
set -euo pipefail

ROOT="${VLAUNCH_ROOT:-/opt/vlaunch}"
PYTHON="$ROOT/.venv/bin/python3"

if [[ ! -x "$PYTHON" ]]; then
    echo "apply-network: the application environment is missing" >&2
    exit 1
fi

cd "$ROOT"
exec "$PYTHON" -m app.network apply-staged
