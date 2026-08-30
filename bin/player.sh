#!/bin/bash
# Player service entry point. Owns tty1 and the DRM output.
#
# It runs as root because grabbing DRM master on a bare console and writing the
# ALSA state file both want privileges that are awkward to hand to a normal
# user. The web panel, which is the part exposed to the network, does not.
set -euo pipefail

ROOT="${VLAUNCH_ROOT:-/opt/vlaunch}"
RUN_DIR="${VLAUNCH_RUN_DIR:-/run/vlaunch}"
CONFIG="$ROOT/config.json"
SOCKET="$RUN_DIR/mpv.sock"
FAIL_FILE="$RUN_DIR/player-failures"
INFO_PNG="$RUN_DIR/info.png"
BLANK_PNG="$RUN_DIR/blank.png"
MPV_LOG="$RUN_DIR/mpv.log"
SIGNATURE_FILE="$RUN_DIR/info-signature"
DEV="${VLAUNCH_DEV:-0}"

# The panel gets read and search on this directory, never write. Everything in
# here is written by root under a fixed name, and a panel that could create
# entries could replace one with a symlink and have root truncate the target.
# The panel writes into the subdirectory it owns instead.
mkdir -p "$RUN_DIR"
chgrp vlaunch "$RUN_DIR" 2>/dev/null || true
chmod 0750 "$RUN_DIR" 2>/dev/null || true
mkdir -p "$RUN_DIR/panel"
chown vlaunch:vlaunch "$RUN_DIR/panel" 2>/dev/null || true
chmod 0700 "$RUN_DIR/panel" 2>/dev/null || true

cd "$ROOT"

PYTHON="$ROOT/.venv/bin/python3"
if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3 || true)"
fi

log() { echo "player: $*" >&2; }

# ---------------------------------------------------------------- config

LOOP_MODE="forever"
LOOP_COUNT="3"
VOLUME="100"
HWDEC="auto"
MUTE="false"
ACTIVE=""
SHOW_INFO="true"

if [[ -r "$CONFIG" ]]; then
    # Two notes on this, both learned the hard way.
    # jq treats false the same as null for the // operator, so a config with
    # loop disabled would read back as enabled. Hence the explicit null tests.
    # And one value per line rather than @tsv, because tab is an IFS whitespace
    # character: read collapses the run of tabs around an empty active_media and
    # every field after it shifts, which used to leave a fresh box on a black
    # screen instead of the address screen.
    mapfile -t CFG < <(jq -r '
        (if .loop_mode == null then (if .loop == false then "once" else "forever" end)
         else .loop_mode end),
        (if .loop_count == null then 3 else .loop_count end),
        (if .volume == null then 100 else .volume end),
        (if .hwdec == null then "auto" else .hwdec end),
        (if .mute_on_boot == null then false else .mute_on_boot end),
        (if .active_media == null then "" else .active_media end),
        (if .show_info_screen_when_idle == null then true else .show_info_screen_when_idle end)
    ' "$CONFIG" 2>/dev/null || true)
    if [[ ${#CFG[@]} -eq 7 ]]; then
        LOOP_MODE="${CFG[0]}"
        LOOP_COUNT="${CFG[1]}"
        VOLUME="${CFG[2]}"
        HWDEC="${CFG[3]}"
        MUTE="${CFG[4]}"
        ACTIVE="${CFG[5]}"
        SHOW_INFO="${CFG[6]}"
    else
        log "config.json could not be parsed, using built in defaults"
    fi
else
    log "no config at $CONFIG, using built in defaults"
fi

[[ "$VOLUME" =~ ^[0-9]+$ ]] || VOLUME=100
[[ "$VOLUME" -le 100 ]] || VOLUME=100
[[ "$LOOP_COUNT" =~ ^[0-9]+$ ]] || LOOP_COUNT=3
[[ "$LOOP_COUNT" -ge 1 ]] || LOOP_COUNT=1
case "$LOOP_MODE" in
    forever | count | once) : ;;
    *) LOOP_MODE="forever" ;;
esac
case "$HWDEC" in
    auto | auto-safe | auto-copy | vaapi | vaapi-copy | no) : ;;
    *) HWDEC="auto" ;;
esac

# ---------------------------------------------------------------- audio

# apply prints the chosen device on stdout and its log on stderr, which the
# journal already captures.
ALSA_DEV=""
if [[ -n "$PYTHON" ]]; then
    ALSA_DEV="$("$PYTHON" -m app.audio apply || true)"
    ALSA_DEV="$(printf '%s' "$ALSA_DEV" | tr -d '[:space:]')"
fi
if [[ -z "$ALSA_DEV" ]]; then
    log "no ALSA device resolved, mpv will use the system default"
fi

# ---------------------------------------------------------------- what to play

MEDIA=""
IS_IMAGE="no"

if [[ -n "$ACTIVE" && "$ACTIVE" != "null" ]]; then
    CANDIDATE="$ROOT/media/$ACTIVE"
    if [[ -f "$CANDIDATE" ]]; then
        MEDIA="$CANDIDATE"
    else
        log "active media $ACTIVE is missing from $ROOT/media"
    fi
fi

build_info_screen() {
    local signature
    if signature="$("$ROOT/bin/infoscreen.sh" "$INFO_PNG")"; then
        printf '%s\n' "$signature" >"$SIGNATURE_FILE"
        return 0
    fi
    return 1
}

if [[ -z "$MEDIA" ]]; then
    if [[ "$SHOW_INFO" == "true" ]]; then
        if build_info_screen; then
            MEDIA="$INFO_PNG"
            IS_IMAGE="yes"
            log "no active media, showing the info screen"
        fi
    fi
    if [[ -z "$MEDIA" ]]; then
        ffmpeg -hide_banner -loglevel error -y -f lavfi -i "color=c=black:s=1920x1080" \
            -frames:v 1 "$BLANK_PNG" >/dev/null 2>&1 || true
        if [[ -f "$BLANK_PNG" ]]; then
            MEDIA="$BLANK_PNG"
            IS_IMAGE="yes"
            log "no active media, showing a black screen"
        else
            log "nothing to display and no fallback image could be built, sleeping"
            sleep 30
            exit 1
        fi
    fi
fi

# ---------------------------------------------------------------- mpv args

FAILURES=0
if [[ -r "$FAIL_FILE" ]]; then
    FAILURES="$(cat "$FAIL_FILE" 2>/dev/null || echo 0)"
    [[ "$FAILURES" =~ ^[0-9]+$ ]] || FAILURES=0
fi

mpv_supports() {
    # Not a pipe into grep -q: that exits on the first match, mpv dies of
    # SIGPIPE partway through its listing, and pipefail then reports a
    # perfectly supported option as missing.
    local listing
    listing="$(mpv --list-options 2>/dev/null || true)"
    [[ "$listing" == *"--$1"* ]]
}

ARGS=(
    --no-config
    --no-osc
    --no-osd-bar
    --osd-level=0
    --no-input-default-bindings
    --input-vo-keyboard=no
    --cursor-autohide=always
    --input-ipc-server="$SOCKET"
    --msg-level=all=warn
    --term-status-msg=
    --volume-max=100
)

if [[ "$DEV" == "1" ]]; then
    ARGS+=(--vo=null --ao=null)
    log "dev mode, video and audio outputs are null"
elif [[ "$FAILURES" -ge 3 ]]; then
    # Cheap boxes with broken VA drivers land here. Software decode always works.
    log "mpv failed $FAILURES times in a row, falling back to plain DRM with software decode"
    ARGS+=(--vo=drm --drm-connector=auto --hwdec=no)
else
    ARGS+=(--vo=gpu --gpu-context=drm --drm-connector=auto --hwdec="$HWDEC")
fi

if [[ "$DEV" != "1" ]]; then
    if [[ "$IS_IMAGE" == "yes" ]]; then
        # The idle screen has no sound, and not holding the ALSA device lets the
        # web panel probe outputs while the box is idle.
        ARGS+=(--audio=no)
    else
        ARGS+=(--ao=alsa)
        if [[ -n "$ALSA_DEV" ]]; then
            ARGS+=(--audio-device="alsa/$ALSA_DEV")
        fi
        # A dead audio device must not take the video down with it.
        if mpv_supports "audio-fallback-to-null"; then
            ARGS+=(--audio-fallback-to-null=yes)
        fi
    fi
fi

if [[ "$IS_IMAGE" == "yes" ]]; then
    ARGS+=(--image-display-duration=inf --loop-file=inf)
else
    ARGS+=(--volume="$VOLUME")
    if [[ "$MUTE" == "true" ]]; then
        ARGS+=(--mute=yes)
    fi
    case "$LOOP_MODE" in
        forever)
            ARGS+=(--loop-file=inf)
            ;;
        count)
            # mpv counts total plays here, not extra repeats.
            ARGS+=(--loop-file="$LOOP_COUNT")
            # Hold the last frame instead of dropping back to a bare console.
            ARGS+=(--keep-open=yes --keep-open-pause=no)
            ;;
        once)
            ARGS+=(--keep-open=yes --keep-open-pause=no)
            ;;
    esac
fi

ARGS+=("$MEDIA")

# ---------------------------------------------------------------- watchers

WATCHER_PIDS=()

start_socket_permission_fix() {
    # mpv creates the socket with the unit umask. This is the belt to that
    # braces so the web panel can always reach it.
    (
        for _ in $(seq 1 100); do
            if [[ -S "$SOCKET" ]]; then
                chgrp vlaunch "$SOCKET" 2>/dev/null || true
                chmod 0660 "$SOCKET" 2>/dev/null || true
                exit 0
            fi
            sleep 0.2
        done
    ) &
    WATCHER_PIDS+=("$!")
}

start_decode_logger() {
    (
        sleep 6
        if [[ -S "$SOCKET" && -n "$PYTHON" ]]; then
            "$PYTHON" - <<'PYEOF' 2>/dev/null || true
from app import player

decoder = player.get_property("hwdec-current")
codec = player.get_property("video-codec")
size = (player.get_property("width"), player.get_property("height"))
print(f"player: decode path {decoder}, codec {codec}, size {size[0]}x{size[1]}")
PYEOF
        fi
    ) >&2 &
    WATCHER_PIDS+=("$!")
}

start_info_watcher() {
    # Addresses arrive late when DHCP is slow, so the idle screen is rebuilt
    # whenever the hostname, address list or port changes.
    (
        while true; do
            sleep 30
            [[ -S "$SOCKET" ]] || continue
            NEW="$("$ROOT/bin/infoscreen.sh" "$INFO_PNG" 2>/dev/null || true)"
            [[ -n "$NEW" ]] || continue
            OLD="$(cat "$SIGNATURE_FILE" 2>/dev/null || true)"
            if [[ "$NEW" != "$OLD" ]]; then
                printf '%s\n' "$NEW" >"$SIGNATURE_FILE"
                echo "player: addresses changed, reloading the info screen" >&2
                "$PYTHON" -c 'import sys; from app import player; player.loadfile(sys.argv[1])' \
                    "$INFO_PNG" >/dev/null 2>&1 || true
            fi
        done
    ) &
    WATCHER_PIDS+=("$!")
}

# shellcheck disable=SC2317  # runs from the EXIT trap, not inline
cleanup() {
    local pid
    if [[ ${#WATCHER_PIDS[@]} -eq 0 ]]; then
        return 0
    fi
    for pid in "${WATCHER_PIDS[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
}
trap cleanup EXIT

# ---------------------------------------------------------------- run

rm -f "$SOCKET"
: >"$MPV_LOG"

log "starting mpv on ${MEDIA##*/}, loop ${LOOP_MODE}, attempt $((FAILURES + 1))"

start_socket_permission_fix
start_decode_logger
if [[ "$MEDIA" == "$INFO_PNG" ]]; then
    start_info_watcher
fi

START_TIME="$(date +%s)"
TERMINATED=0

# Backgrounding a job in a non interactive shell points its stdin at /dev/null.
# mpv wants the console it was given so its DRM backend can drive the VT, so the
# inherited tty is handed back to it explicitly.
exec 3<&0
# mpv writes its diagnostics to stdout, not stderr, so both streams are captured
# or the DRM master hint below never has anything to match on.
mpv "${ARGS[@]}" <&3 &> >(tee -a "$MPV_LOG" >&2) &
MPV_PID=$!

# shellcheck disable=SC2317  # runs from the TERM and INT traps, not inline
forward() {
    TERMINATED=1
    kill -TERM "$MPV_PID" 2>/dev/null || true
}
trap forward TERM INT

# A signal interrupts wait and it returns before mpv has actually gone, so keep
# waiting until the process is really finished.
RC=0
while true; do
    RC=0
    wait "$MPV_PID" || RC=$?
    if [[ "$RC" -lt 128 ]] || ! kill -0 "$MPV_PID" 2>/dev/null; then
        break
    fi
done
trap - TERM INT
sleep 0.2

RUNTIME=$(($(date +%s) - START_TIME))

# A restart asked for by the panel, or a run that lasted a while, is not the
# broken driver case the fallback exists for.
if [[ "$RC" -eq 0 || "$TERMINATED" -eq 1 || "$RUNTIME" -ge 30 ]]; then
    if [[ "$FAILURES" -ge 3 ]]; then
        # The fallback path worked. Stay on it until the next boot clears /run,
        # rather than paying for three broken attempts on every restart.
        echo "$FAILURES" >"$FAIL_FILE"
    else
        echo 0 >"$FAIL_FILE"
    fi
else
    echo $((FAILURES + 1)) >"$FAIL_FILE"
fi

if [[ "$RC" -eq 0 ]]; then
    exit 0
fi

if [[ "$TERMINATED" -eq 1 ]]; then
    # Asked to stop. Reporting that as a failure would fill the journal the
    # operator reads with fake crashes on every restart from the console.
    log "stop requested, mpv exited with status $RC after ${RUNTIME}s"
    exit 0
fi

log "mpv exited with status $RC after ${RUNTIME}s"

if [[ -s "$MPV_LOG" ]]; then
    log "last lines from mpv:"
    tail -n 40 "$MPV_LOG" >&2 || true
fi

if grep -qiE 'drm master|permission denied|failed to set.*master|no drm|vt_|could not open drm' "$MPV_LOG" 2>/dev/null; then
    log "mpv could not take control of the display. Something else is holding the console."
    log "Check that getty@tty1 is disabled and that no other process owns /dev/dri."
fi

exit "$RC"
