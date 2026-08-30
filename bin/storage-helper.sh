#!/bin/bash
# Applies the storage request the console staged in /run/vlaunch.
#
# Takes no arguments for the same reason as apply-network.sh. The Python side
# refuses anything that is not a removable drive and never touches the disk the
# system is running from.
set -euo pipefail

ROOT="${VLAUNCH_ROOT:-/opt/vlaunch}"
PYTHON="$ROOT/.venv/bin/python3"

if [[ ! -x "$PYTHON" ]]; then
    echo "storage-helper: the application environment is missing" >&2
    exit 1
fi

cd "$ROOT"
exec "$PYTHON" -m app.storage apply-staged
