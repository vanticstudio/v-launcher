#!/bin/bash
# Debounced player restart after a display hotplug. Started by udev through
# vlaunch-hdmi-reload.service.
set -euo pipefail

RUN_DIR="${VLAUNCH_RUN_DIR:-/run/vlaunch}"
STAMP="$RUN_DIR/hdmi-hotplug.stamp"
DEBOUNCE=20
SETTLE=5

mkdir -p "$RUN_DIR"

NOW="$(date +%s)"
LAST=0
if [[ -r "$STAMP" ]]; then
    LAST="$(cat "$STAMP" 2>/dev/null || echo 0)"
    [[ "$LAST" =~ ^[0-9]+$ ]] || LAST=0
fi

if [[ $((NOW - LAST)) -lt "$DEBOUNCE" ]]; then
    echo "hdmi hotplug: ignored, the player restarted $((NOW - LAST))s ago" >&2
    exit 0
fi

printf '%s\n' "$NOW" >"$STAMP"

# An AV receiver waking up renegotiates several times. Let it settle first.
sleep "$SETTLE"

if systemctl is-active --quiet vlaunch-player.service; then
    echo "hdmi hotplug: display changed, restarting the player" >&2
    systemctl restart vlaunch-player.service
else
    echo "hdmi hotplug: player is not running, nothing to do" >&2
fi
