#!/bin/bash
# Installer for the headless video launcher appliance.
# Run as root on the target box. Safe to run again at any time.
set -euo pipefail

DEST="/opt/vlaunch"
SERVICE_USER="vlaunch"
VENV="$DEST/.venv"
STATE_DIR="/var/lib/vlaunch"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLOUD_INIT_MARKER="$DEST/.cloud-init-disabled-by-vlaunch"
GRUB_FILE="/etc/default/grub"
GRUB_BACKUP="/etc/default/grub.vlaunch.bak"

STEP=0

step() {
    STEP=$((STEP + 1))
    echo
    echo "==> [$STEP] $*"
}

info() { echo "    $*"; }
warn() { echo "    WARNING: $*" >&2; }
die() {
    echo
    echo "ERROR: $*" >&2
    exit 1
}

# ---------------------------------------------------------------- checks

if [[ "$(id -u)" -ne 0 ]]; then
    die "run this with sudo"
fi

# The player takes tty1 and hangs up whatever was on it, which would kill this
# script and the admin would never see whether it finished.
CURRENT_TTY="$(tty 2>/dev/null || true)"
if [[ "$CURRENT_TTY" == "/dev/tty1" ]]; then
    die "the player takes over tty1 during install.
    Press Ctrl+Alt+F2 for a second console and log in there, or install over SSH,
    then run this again."
fi

step "Checking the operating system"
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    info "found ${PRETTY_NAME:-unknown}"
    if [[ "${ID:-}" != "ubuntu" ]] || [[ "${VERSION_ID:-}" != "22.04" && "${VERSION_ID:-}" != "24.04" ]]; then
        warn "this was built for Ubuntu Server 22.04 or 24.04, continuing anyway"
    fi
else
    warn "no /etc/os-release, cannot identify the operating system, continuing"
fi

# ---------------------------------------------------------------- packages

step "Installing packages"
export DEBIAN_FRONTEND=noninteractive

REQUIRED_PACKAGES=(
    mpv
    ffmpeg
    alsa-utils
    jq
    python3
    python3-venv
    python3-pip
    fonts-dejavu-core
    netplan.io
    e2fsprogs
    util-linux
)
OPTIONAL_PACKAGES=(vainfo mesa-va-drivers intel-media-va-driver)

if ! apt-get update; then
    warn "apt-get update failed, trying to continue with the cached lists"
fi

apt-get install -y "${REQUIRED_PACKAGES[@]}" ||
    die "could not install the required packages, check the network and try again"

# These only matter on Intel graphics. A box without them still plays video.
for package in "${OPTIONAL_PACKAGES[@]}"; do
    if apt-get install -y "$package" >/dev/null 2>&1; then
        info "installed $package"
    else
        warn "$package is not available on this hardware, skipping"
    fi
done

# ---------------------------------------------------------------- user

step "Creating the $SERVICE_USER system user"
# The group is created first and named explicitly. Both systemd units and the
# ownership of /opt/vlaunch depend on it existing, and whether useradd would
# create it on its own depends on login.defs.
if getent group "$SERVICE_USER" >/dev/null 2>&1; then
    info "group already exists"
else
    groupadd --system "$SERVICE_USER"
    info "group created"
fi

if id -u "$SERVICE_USER" >/dev/null 2>&1; then
    info "user already exists"
else
    useradd --system --gid "$SERVICE_USER" --create-home \
        --home-dir "/var/lib/$SERVICE_USER" --shell /usr/sbin/nologin "$SERVICE_USER"
    info "user created"
fi

WANTED_GROUPS=(video render audio tty systemd-journal)
ADD_GROUPS=()
for group in "${WANTED_GROUPS[@]}"; do
    if getent group "$group" >/dev/null 2>&1; then
        ADD_GROUPS+=("$group")
    else
        warn "group $group does not exist on this system, skipping"
    fi
done
if [[ ${#ADD_GROUPS[@]} -gt 0 ]]; then
    GROUP_LIST="$(printf '%s,' "${ADD_GROUPS[@]}")"
    GROUP_LIST="${GROUP_LIST%,}"
    usermod -aG "$GROUP_LIST" "$SERVICE_USER"
    info "groups: $GROUP_LIST"
fi

# ---------------------------------------------------------------- services down

step "Stopping the services while files are replaced"
for unit in vlaunch-web.service vlaunch-player.service; do
    if systemctl list-unit-files "$unit" >/dev/null 2>&1 && systemctl is-active --quiet "$unit"; then
        systemctl stop "$unit"
        info "stopped $unit"
    fi
done

# ---------------------------------------------------------------- files

step "Copying the application to $DEST"
mkdir -p "$DEST"

if [[ "$SRC" == "$DEST" ]]; then
    info "already running from $DEST, nothing to copy"
else
    # config.json is a symlink into the state directory and is never copied.
    PAYLOAD=(
        app
        bin
        config
        systemd
        udev
        tests
        requirements.txt
        install.sh
        uninstall.sh
        Makefile
        pyproject.toml
        README.md
        CLAUDE.md
        BUILD_PROMPT.md
    )
    for item in "${PAYLOAD[@]}"; do
        [[ -e "$SRC/$item" ]] || continue
        # Directories are replaced wholesale so removed files do not linger.
        rm -rf "${DEST:?}/$item"
        cp -a "$SRC/$item" "$DEST/"
    done
    for item in "${PAYLOAD[@]}"; do
        [[ -e "$DEST/$item" ]] || continue
        chown -R root:root "$DEST/$item"
        chmod -R go-w "$DEST/$item"
    done
    info "copied ${#PAYLOAD[@]} entries"
fi

find "$DEST/bin" -name '*.sh' -exec chmod 0755 {} +

step "Preparing the media directory"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0775 "$DEST/media"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$DEST/media/.tmp"
chown -R "$SERVICE_USER":"$SERVICE_USER" "$DEST/media"
info "media at $DEST/media"

# Nothing the panel user can write to may sit on the Python module path, and
# the helpers run python from here, so /opt/vlaunch belongs to root outright.
# The panel's own state lives in /var/lib/vlaunch instead.
chown root:root "$DEST"
chmod 0755 "$DEST"

# ---------------------------------------------------------------- python

step "Building the Python environment"
if [[ ! -x "$VENV/bin/python3" ]]; then
    python3 -m venv "$VENV"
    info "created $VENV"
else
    info "$VENV already exists"
fi

if "$VENV/bin/python3" -c 'import fastapi, uvicorn, jinja2' >/dev/null 2>&1; then
    info "dependencies already installed, skipping pip"
else
    info "this is the only step that needs the internet"
    "$VENV/bin/python3" -m pip install --upgrade pip >/dev/null 2>&1 ||
        warn "could not upgrade pip, continuing"
    "$VENV/bin/python3" -m pip install -r "$DEST/requirements.txt" ||
        die "pip could not install the dependencies, connect Ethernet and run this again"
fi

# ---------------------------------------------------------------- config

step "Setting up the configuration"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$STATE_DIR"

# Installs made before the config moved kept it inside /opt/vlaunch. Bring it
# across rather than losing somebody's settings.
if [[ -f "$DEST/config.json" && ! -L "$DEST/config.json" ]]; then
    mv "$DEST/config.json" "$STATE_DIR/config.json"
    info "moved the existing config.json to $STATE_DIR"
fi

if [[ -f "$STATE_DIR/config.json" ]]; then
    info "keeping the existing config.json"
else
    install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0644 \
        "$DEST/config/default.json" "$STATE_DIR/config.json"
    info "wrote a fresh config.json from the packaged defaults"
fi
chown "$SERVICE_USER":"$SERVICE_USER" "$STATE_DIR/config.json"
chmod 0644 "$STATE_DIR/config.json"

# The documented path still works, and the link itself lives in a directory
# only root can write, so the panel cannot repoint it.
ln -sfn "$STATE_DIR/config.json" "$DEST/config.json"
info "config at $STATE_DIR/config.json, linked from $DEST/config.json"

# ---------------------------------------------------------------- privileges

step "Installing the sudoers rule"
# app/player.py and app/audio.py resolve these the same way. sudoers matches the
# command path literally, so the two sides have to agree exactly.
if [[ -x /usr/bin/systemctl ]]; then
    SYSTEMCTL_BIN="/usr/bin/systemctl"
else
    SYSTEMCTL_BIN="$(command -v systemctl || echo /bin/systemctl)"
fi
if [[ -x /usr/sbin/alsactl ]]; then
    ALSACTL_BIN="/usr/sbin/alsactl"
else
    ALSACTL_BIN="$(command -v alsactl || echo /sbin/alsactl)"
fi
info "systemctl at $SYSTEMCTL_BIN, alsactl at $ALSACTL_BIN"
SUDOERS_TMP="$(mktemp)"
cat >"$SUDOERS_TMP" <<EOF
# Managed by the video launcher installer. Exact commands only, no wildcards.
Cmnd_Alias VLAUNCH_PLAYER = $SYSTEMCTL_BIN restart vlaunch-player.service, \\
                            $SYSTEMCTL_BIN start vlaunch-player.service, \\
                            $SYSTEMCTL_BIN stop vlaunch-player.service, \\
                            $SYSTEMCTL_BIN --no-block restart vlaunch-web.service
Cmnd_Alias VLAUNCH_POWER = $SYSTEMCTL_BIN reboot, $SYSTEMCTL_BIN poweroff
Cmnd_Alias VLAUNCH_ALSA = $ALSACTL_BIN store
Cmnd_Alias VLAUNCH_NET = $DEST/bin/apply-network.sh
Cmnd_Alias VLAUNCH_DISK = $DEST/bin/storage-helper.sh
$SERVICE_USER ALL=(root) NOPASSWD: VLAUNCH_PLAYER, VLAUNCH_POWER, VLAUNCH_ALSA, \\
                                   VLAUNCH_NET, VLAUNCH_DISK
EOF
if visudo -cf "$SUDOERS_TMP" >/dev/null; then
    install -m 0440 -o root -g root "$SUDOERS_TMP" /etc/sudoers.d/vlaunch
    info "installed /etc/sudoers.d/vlaunch"
else
    rm -f "$SUDOERS_TMP"
    die "the generated sudoers file did not validate, nothing was changed"
fi
rm -f "$SUDOERS_TMP"

# ---------------------------------------------------------------- units

step "Backing up the network configuration"
NETPLAN_BACKUP="$DEST/.netplan-backup"
if [[ -d /etc/netplan ]] && [[ ! -d "$NETPLAN_BACKUP" ]]; then
    mkdir -p "$NETPLAN_BACKUP"
    # Copied once, before the console has ever written a netplan file, so
    # uninstall can put the box back exactly as it was found.
    cp -a /etc/netplan/. "$NETPLAN_BACKUP/" 2>/dev/null || true
    chmod 0700 "$NETPLAN_BACKUP"
    info "kept a copy of /etc/netplan in $NETPLAN_BACKUP"
else
    info "network configuration already backed up"
fi

step "Installing the systemd units, udev rule and runtime directory"
install -m 0644 "$DEST/systemd/vlaunch-player.service" /etc/systemd/system/
install -m 0644 "$DEST/systemd/vlaunch-web.service" /etc/systemd/system/
install -m 0644 "$DEST/systemd/vlaunch-hdmi-reload.service" /etc/systemd/system/
install -m 0644 "$DEST/systemd/vlaunch.tmpfiles.conf" /etc/tmpfiles.d/vlaunch.conf
install -m 0644 "$DEST/udev/99-vlaunch-hdmi.rules" /etc/udev/rules.d/

systemctl daemon-reload
systemd-tmpfiles --create /etc/tmpfiles.d/vlaunch.conf || warn "could not create /run/vlaunch yet"
udevadm control --reload-rules || warn "could not reload the udev rules"
udevadm trigger --subsystem-match=drm || warn "could not trigger a udev rescan"

# ---------------------------------------------------------------- console

step "Freeing the console"
if systemctl is-enabled getty@tty1.service >/dev/null 2>&1 ||
    systemctl is-active getty@tty1.service >/dev/null 2>&1; then
    systemctl disable --now getty@tty1.service || warn "could not disable getty@tty1"
    info "getty@tty1 disabled so no login prompt draws over the video"
else
    info "getty@tty1 already disabled"
fi

step "Stopping the boot from waiting on the network"
for unit in systemd-networkd-wait-online.service NetworkManager-wait-online.service; do
    if systemctl mask "$unit" >/dev/null 2>&1; then
        info "masked $unit"
    else
        info "$unit is not present"
    fi
done

if [[ -f /etc/cloud/cloud-init.disabled ]]; then
    info "cloud-init already disabled"
else
    mkdir -p /etc/cloud
    touch /etc/cloud/cloud-init.disabled
    touch "$CLOUD_INIT_MARKER"
    info "disabled cloud-init"
fi

# ---------------------------------------------------------------- grub

step "Setting the kernel command line"
if [[ ! -f "$GRUB_FILE" ]]; then
    warn "no $GRUB_FILE on this system, skipping"
else
    [[ -f "$GRUB_BACKUP" ]] || cp -a "$GRUB_FILE" "$GRUB_BACKUP"
    # The helper exits 1 when the line already carries every token we want.
    GRUB_RC=0
    python3 - "$GRUB_FILE" <<'PYEOF' || GRUB_RC=$?
import re
import sys

WANTED = ["quiet", "loglevel=3", "vt.global_cursor_default=0", "consoleblank=0"]
KEY = "GRUB_CMDLINE_LINUX_DEFAULT"
path = sys.argv[1]

with open(path, encoding="utf-8") as handle:
    lines = handle.read().splitlines()

pattern = re.compile(r'^\s*' + KEY + r'\s*=\s*(.*)$')
index = None
current = ""
for position, line in enumerate(lines):
    match = pattern.match(line)
    if match:
        index = position
        value = match.group(1).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        current = value

tokens = current.split()
changed = False
for token in WANTED:
    if token not in tokens:
        tokens.append(token)
        changed = True

if not changed and index is not None:
    sys.exit(1)

new_line = f'{KEY}="{" ".join(tokens)}"'
if index is None:
    lines.append(new_line)
else:
    lines[index] = new_line

with open(path, "w", encoding="utf-8") as handle:
    handle.write("\n".join(lines) + "\n")
sys.exit(0)
PYEOF
    if [[ "$GRUB_RC" -eq 0 ]]; then
        info "updated $GRUB_FILE"
        if command -v update-grub >/dev/null 2>&1; then
            update-grub || warn "update-grub failed, the current kernel command line stays in place"
        elif command -v grub-mkconfig >/dev/null 2>&1; then
            grub-mkconfig -o /boot/grub/grub.cfg ||
                warn "grub-mkconfig failed, the current kernel command line stays in place"
        else
            warn "no grub tooling found, skipping"
        fi
    else
        info "kernel command line already has everything it needs"
    fi
fi

# ---------------------------------------------------------------- audio

step "Opening the mixer to full volume"
if (cd "$DEST" && "$VENV/bin/python3" -m app.audio apply >/dev/null); then
    info "audio configured"
else
    warn "no audio device could be selected yet, the panel can sort this out later"
fi

# ---------------------------------------------------------------- start

step "Enabling and starting the services"
systemctl enable vlaunch-player.service vlaunch-web.service >/dev/null
systemctl restart vlaunch-web.service
systemctl restart vlaunch-player.service
sleep 2

for unit in vlaunch-player.service vlaunch-web.service; do
    if systemctl is-active --quiet "$unit"; then
        info "$unit is running"
    else
        warn "$unit is not running, check: journalctl -u $unit -n 50"
    fi
done

# ---------------------------------------------------------------- report

PORT="$(jq -r '.web_port // 7777' "$DEST/config.json" 2>/dev/null || echo 7777)"
mapfile -t ADDRESSES < <(
    ip -o -4 addr show scope global 2>/dev/null |
        awk '{split($4, a, "/"); print a[1]}' |
        grep -v '^127\.' || true
)

echo
echo "######################################################################"
echo "#"
echo "#  Video launcher installed"
echo "#"
if [[ ${#ADDRESSES[@]} -eq 0 ]]; then
    echo "#  No network address yet. Plug in Ethernet and check again with:"
    echo "#      ip -4 addr"
else
    echo "#  Open the panel from any device on this network:"
    for ADDRESS in "${ADDRESSES[@]}"; do
        echo "#      http://${ADDRESS}:${PORT}"
    done
fi
echo "#"
echo "#  Hostname:  $(hostname)"
echo "#  Media:     $DEST/media"
echo "#  Config:    $DEST/config.json"
echo "#  Logs:      journalctl -u vlaunch-player -f"
echo "#"
echo "#  Reboot once to confirm it comes up clean."
echo "#"
echo "######################################################################"
echo
