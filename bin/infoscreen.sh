#!/bin/bash
# Builds the idle screen PNG shown when there is no video loaded.
# Whoever plugged the box in reads this from across the room, so it is large.
set -euo pipefail

ROOT="${VLAUNCH_ROOT:-/opt/vlaunch}"
RUN_DIR="${VLAUNCH_RUN_DIR:-/run/vlaunch}"
CONFIG="$ROOT/config.json"
OUT="${1:-$RUN_DIR/info.png}"

WIDTH=1920
HEIGHT=1080
BG="0x0d0f11"
FG="0xf2f4f6"
MUTED="0x9aa4af"
ACCENT="0x4da3ff"

FONT="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
if [[ ! -f "$FONT" ]]; then
    FONT="$(find /usr/share/fonts -name '*.ttf' -print -quit 2>/dev/null || true)"
fi
if [[ -z "$FONT" || ! -f "$FONT" ]]; then
    echo "infoscreen: no usable font found, cannot build the info screen" >&2
    exit 1
fi

PORT="7777"
if [[ -r "$CONFIG" ]]; then
    PORT="$(jq -r '.web_port // 7777' "$CONFIG" 2>/dev/null || echo 7777)"
fi
[[ "$PORT" =~ ^[0-9]+$ ]] || PORT=7777

HOSTNAME_TEXT="$(hostname 2>/dev/null || echo "video launcher")"

mapfile -t ADDRESSES < <(
    ip -o -4 addr show scope global 2>/dev/null |
        awk '{split($4, a, "/"); print a[1]}' |
        grep -v '^127\.' || true
)

mkdir -p "$RUN_DIR"
TEXT_DIR="$RUN_DIR/infotext"
rm -rf "$TEXT_DIR"
mkdir -p "$TEXT_DIR"

# drawtext needs half the ASCII table escaped, so every string goes through a
# file instead. textfile= takes the content verbatim.
write_line() {
    printf '%s' "$2" > "$TEXT_DIR/$1.txt"
}

FILTERS=()
add_text() {
    local file="$1" size="$2" colour="$3" ypos="$4"
    FILTERS+=("drawtext=fontfile=${FONT}:textfile=${TEXT_DIR}/${file}.txt:fontsize=${size}:fontcolor=${colour}:x=(w-text_w)/2:y=${ypos}")
}

FILTERS+=("drawbox=x=0:y=0:w=${WIDTH}:h=16:color=${ACCENT}:t=fill")

write_line idle "No video loaded"
add_text idle 56 "$MUTED" 110

write_line host "$HOSTNAME_TEXT"
add_text host 104 "$FG" 200

if [[ ${#ADDRESSES[@]} -eq 0 ]]; then
    write_line prompt "No network connection"
    add_text prompt 60 "$MUTED" 400
    write_line hint "Plug in an Ethernet cable to load a video"
    add_text hint 48 "$MUTED" 500
else
    write_line prompt "Open this address in a browser"
    add_text prompt 56 "$MUTED" 400
    Y=490
    INDEX=0
    for ADDRESS in "${ADDRESSES[@]}"; do
        INDEX=$((INDEX + 1))
        if [[ $INDEX -gt 4 ]]; then
            break
        fi
        write_line "url${INDEX}" "http://${ADDRESS}:${PORT}"
        add_text "url${INDEX}" 92 "$ACCENT" "$Y"
        Y=$((Y + 116))
    done
fi

write_line footer "Drop a video file onto that page and playback starts"
add_text footer 42 "$MUTED" 940

FILTER_CHAIN="$(
    IFS=,
    echo "${FILTERS[*]}"
)"

TMP="${OUT}.tmp.png"
FFMPEG_ERR="$RUN_DIR/infoscreen-ffmpeg.log"
if ! ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "color=c=${BG}:s=${WIDTH}x${HEIGHT}" \
    -vf "$FILTER_CHAIN" \
    -frames:v 1 "$TMP" >/dev/null 2>"$FFMPEG_ERR"; then
    echo "infoscreen: ffmpeg could not build the info screen" >&2
    tail -n 10 "$FFMPEG_ERR" >&2 || true
    rm -f "$TMP"
    exit 1
fi

mv -f "$TMP" "$OUT"

# The player uses this to notice an address change without re-reading the image.
printf '%s|%s|%s\n' "$HOSTNAME_TEXT" "${ADDRESSES[*]:-none}" "$PORT"
