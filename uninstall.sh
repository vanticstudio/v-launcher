#!/bin/bash
# Puts the box back to a normal login prompt. Asks nothing.
# Media and config survive unless --purge is passed.
set -euo pipefail

DEST="/opt/vlaunch"
SERVICE_USER="vlaunch"
STATE_DIR="/var/lib/vlaunch"
CLOUD_INIT_MARKER="$DEST/.cloud-init-disabled-by-vlaunch"
GRUB_FILE="/etc/default/grub"
GRUB_BACKUP="/etc/default/grub.vlaunch.bak"
PURGE=0

for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        *)
            echo "usage: $0 [--purge]" >&2
            exit 2
            ;;
    esac
done

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run this with sudo" >&2
    exit 1
fi

info() { echo "    $*"; }
step() {
    echo
    echo "==> $*"
}

step "Stopping and disabling the services"
for unit in vlaunch-web.service vlaunch-player.service vlaunch-hdmi-reload.service; do
    systemctl disable --now "$unit" >/dev/null 2>&1 || true
    info "$unit stopped"
done

step "Removing the units, rules and privileges"
rm -f /etc/systemd/system/vlaunch-player.service
rm -f /etc/systemd/system/vlaunch-web.service
rm -f /etc/systemd/system/vlaunch-hdmi-reload.service
rm -f /etc/tmpfiles.d/vlaunch.conf
rm -f /etc/udev/rules.d/99-vlaunch-hdmi.rules
rm -f /etc/sudoers.d/vlaunch
systemctl daemon-reload
udevadm control --reload-rules >/dev/null 2>&1 || true
rm -rf /run/vlaunch
info "removed"

step "Releasing the storage and network settings the console owned"
if [[ -f /etc/systemd/system/opt-vlaunch-media.mount ]]; then
    systemctl disable --now opt-vlaunch-media.mount >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/opt-vlaunch-media.mount
    systemctl daemon-reload
    info "external media drive released, the library is back on internal storage"
fi

if [[ -f /etc/netplan/99-vlaunch.yaml ]]; then
    rm -f /etc/netplan/99-vlaunch.yaml
    if command -v netplan >/dev/null 2>&1; then
        netplan generate >/dev/null 2>&1 || true
        netplan apply >/dev/null 2>&1 || true
    fi
    info "removed the netplan file the console wrote"
fi
if [[ -d "$DEST/.netplan-backup" ]]; then
    info "the original network configuration is kept in $DEST/.netplan-backup"
fi

step "Restoring the console login"
systemctl enable --now getty@tty1.service >/dev/null 2>&1 ||
    info "could not enable getty@tty1, check it by hand"
info "getty@tty1 back on"

step "Unmasking the network wait units"
for unit in systemd-networkd-wait-online.service NetworkManager-wait-online.service; do
    systemctl unmask "$unit" >/dev/null 2>&1 || true
    info "$unit unmasked"
done

if [[ -f "$CLOUD_INIT_MARKER" ]]; then
    rm -f /etc/cloud/cloud-init.disabled
    info "cloud-init re-enabled"
else
    info "cloud-init was already disabled before the install, leaving it alone"
fi

step "Restoring the kernel command line"
if [[ -f "$GRUB_BACKUP" ]]; then
    cp -a "$GRUB_BACKUP" "$GRUB_FILE"
    rm -f "$GRUB_BACKUP"
    if command -v update-grub >/dev/null 2>&1; then
        update-grub || info "update-grub failed, edit $GRUB_FILE by hand"
    elif command -v grub-mkconfig >/dev/null 2>&1; then
        grub-mkconfig -o /boot/grub/grub.cfg || info "grub-mkconfig failed"
    fi
    info "restored $GRUB_FILE"
else
    info "no backup of $GRUB_FILE, leaving it as it is"
fi

step "Removing the application"
if [[ "$PURGE" -eq 1 ]]; then
    rm -rf "$DEST" "$STATE_DIR"
    info "removed $DEST and $STATE_DIR including media and config"
else
    for item in app bin config systemd udev tests .venv requirements.txt install.sh \
        uninstall.sh Makefile pyproject.toml README.md CLAUDE.md BUILD_PROMPT.md \
        .netplan-backup; do
        rm -rf "${DEST:?}/$item"
    done
    rm -f "$CLOUD_INIT_MARKER"
    rm -f "$DEST/config.json"
    info "kept $DEST/media and $STATE_DIR/config.json"
    info "run this again with --purge to remove those too"
fi

step "Removing the service user"
if id -u "$SERVICE_USER" >/dev/null 2>&1; then
    if [[ "$PURGE" -eq 1 ]]; then
        userdel -r "$SERVICE_USER" >/dev/null 2>&1 || userdel "$SERVICE_USER" || true
        info "user removed"
    else
        info "keeping the $SERVICE_USER user because $DEST/media still belongs to it"
    fi
fi

echo
echo "Done. Reboot to get the login prompt back on the console."
echo
