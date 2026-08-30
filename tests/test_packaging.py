"""Guards on the things that only bite on the real box.

These read the units, the installer and the shipped assets rather than running
them, because none of it can run on a laptop.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
UNITS = REPO / "systemd"
DEPENDENCY_KEYS = ("After", "Before", "Wants", "Requires", "Requisite", "BindsTo", "PartOf")


def _directives(text: str) -> list[str]:
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        lines.append(line)
    return lines


@pytest.mark.parametrize("unit", ["vlaunch-player.service", "vlaunch-web.service"])
def test_no_unit_waits_on_the_network(unit):
    for line in _directives((UNITS / unit).read_text(encoding="utf-8")):
        key, _, value = line.partition("=")
        if key.strip() in DEPENDENCY_KEYS:
            assert "network" not in value.lower(), f"{unit} depends on {value}"


@pytest.mark.parametrize("unit", ["vlaunch-player.service", "vlaunch-web.service"])
def test_every_unit_restarts_forever(unit):
    text = (UNITS / unit).read_text(encoding="utf-8")
    assert "Restart=always" in text
    assert "StartLimitIntervalSec=0" in text


def test_player_unit_owns_tty1():
    text = (UNITS / "vlaunch-player.service").read_text(encoding="utf-8")
    for setting in (
        "StandardInput=tty",
        "TTYPath=/dev/tty1",
        "TTYReset=yes",
        "TTYVHangup=yes",
        "TTYVTDisallocate=yes",
    ):
        assert setting in text


def test_player_unit_keeps_mpv_output_off_the_screen():
    text = (UNITS / "vlaunch-player.service").read_text(encoding="utf-8")
    assert "StandardOutput=journal" in text
    assert "StandardError=journal" in text


def test_web_unit_runs_unprivileged():
    text = (UNITS / "vlaunch-web.service").read_text(encoding="utf-8")
    assert "User=vlaunch" in text
    assert "User=root" not in text


def test_web_unit_spools_uploads_off_the_tmpfs():
    text = (UNITS / "vlaunch-web.service").read_text(encoding="utf-8")
    assert "TMPDIR=/opt/vlaunch/media/.tmp" in text


def test_installer_never_removes_media_or_config():
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    for line in text.splitlines():
        if "rm -rf" in line or "rm -f" in line:
            assert "media" not in line, line
            assert "config.json" not in line, line


def test_installer_keeps_an_existing_config():
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    assert 'if [[ -f "$STATE_DIR/config.json" ]]; then' in text
    assert "keeping the existing config.json" in text


def test_installer_migrates_a_config_left_by_an_older_install():
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    assert 'mv "$DEST/config.json" "$STATE_DIR/config.json"' in text


def test_nothing_the_panel_can_write_sits_on_the_module_path():
    """The helpers run python from /opt/vlaunch, so anything the panel could
    create there would be imported as root ahead of the standard library."""
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    assert 'chown root:root "$DEST"' in text
    assert 'chmod 0755 "$DEST"' in text
    assert "chmod 1775" not in text
    assert 'STATE_DIR="/var/lib/vlaunch"' in text


def test_the_panel_cannot_create_entries_beside_root_written_files():
    """A directory the panel can write is a directory where it can swap a root
    written filename for a symlink."""
    text = (UNITS / "vlaunch.tmpfiles.conf").read_text(encoding="utf-8")
    assert "d /run/vlaunch 0750 root vlaunch" in text
    assert "d /run/vlaunch/panel 0700 vlaunch vlaunch" in text
    player = (REPO / "bin" / "player.sh").read_text(encoding="utf-8")
    assert 'chmod 0750 "$RUN_DIR"' in player
    assert 'chmod 0700 "$RUN_DIR/panel"' in player


def test_staged_requests_are_read_without_following_a_symlink():
    config_text = (REPO / "app" / "config.py").read_text(encoding="utf-8")
    assert "O_NOFOLLOW" in config_text
    for name in ("network.py", "storage.py"):
        text = (REPO / "app" / name).read_text(encoding="utf-8")
        assert "cfgmod.read_staged(" in text


def test_sudoers_allowlist_matches_what_the_code_calls():
    installer = (REPO / "install.sh").read_text(encoding="utf-8")
    assert "Cmnd_Alias VLAUNCH_PLAYER" in installer
    for verb in ("restart", "start", "stop"):
        assert f"$SYSTEMCTL_BIN {verb} vlaunch-player.service" in installer
    for verb in ("reboot", "poweroff"):
        assert f"$SYSTEMCTL_BIN {verb}" in installer
    assert "$ALSACTL_BIN store" in installer
    assert "*" not in installer.split("Cmnd_Alias VLAUNCH_PLAYER")[1].split("\n$SERVICE_USER")[0]


def test_the_code_only_calls_allowlisted_commands():
    from app import audio, player

    assert player.SYSTEMCTL.endswith("/systemctl")
    calls = re.findall(r'_systemctl\(\["([a-z-]+)"', (REPO / "app" / "player.py").read_text())
    assert set(calls) <= {"restart", "start", "stop", "reboot", "poweroff", "is-active",
                          "is-enabled", "show", "--no-block"}
    assert audio._alsactl_path().endswith("/alsactl")


def test_nothing_is_fetched_from_outside_the_box():
    banned = ("http://", "https://", "//cdn", "googleapis", "unpkg", "jsdelivr", "cdnjs")
    for path in list((REPO / "app" / "templates").iterdir()) + list(
        (REPO / "app" / "static").iterdir()
    ):
        text = path.read_text(encoding="utf-8")
        for marker in banned:
            if marker == "http://" and path.suffix == ".js":
                continue  # the panel builds its own http:// links for display
            if marker in ("http://", "https://") and path.suffix == ".svg":
                continue  # the SVG namespace is a URL, not a fetch
            assert marker not in text, f"{path.name} refers to {marker}"


def test_readme_carries_the_acceptance_checklist():
    spec = (REPO / "BUILD_PROMPT.md").read_text(encoding="utf-8")
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    items = [line.strip() for line in spec.splitlines() if line.strip().startswith("- [ ]")]
    assert len(items) >= 13
    for item in items:
        assert item in readme, f"missing from README: {item}"


def test_udev_rule_targets_drm_hotplug():
    text = (REPO / "udev" / "99-vlaunch-hdmi.rules").read_text(encoding="utf-8")
    assert 'SUBSYSTEM=="drm"' in text
    assert 'ACTION=="change"' in text
    assert "vlaunch-hdmi-reload.service" in text


def test_tmpfiles_gives_the_panel_access_to_the_runtime_directory():
    text = (UNITS / "vlaunch.tmpfiles.conf").read_text(encoding="utf-8")
    assert "d /run/vlaunch 0750 root vlaunch" in text


# ---------------------------------------------------------------- regressions
# Each of these guards a defect that was found and fixed. They run here because
# the box itself cannot be reached from a laptop.


def _player_jq_program() -> str:
    """The jq program bin/player.sh uses to read config.json."""
    text = (REPO / "bin" / "player.sh").read_text(encoding="utf-8")
    start = text.index("mapfile -t CFG < <(jq -r '") + len("mapfile -t CFG < <(jq -r '")
    end = text.index("' \"$CONFIG\"", start)
    return text[start:end]


def _run_player_jq(config: dict) -> list[str]:
    import json
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(config, handle)
        path = handle.name
    result = subprocess.run(
        ["jq", "-r", _player_jq_program(), path],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    lines = result.stdout.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def test_player_config_read_keeps_the_empty_active_media_field():
    """A null active_media used to collapse the field run and shift everything
    after it, which left a fresh box on a black screen instead of the address
    screen."""
    lines = _run_player_jq({"active_media": None, "show_info_screen_when_idle": True})
    assert len(lines) == 7
    assert lines[5] == ""
    assert lines[6] == "true"


def test_player_config_read_honours_a_disabled_loop():
    """jq treats false the same as null for //, so a disabled loop used to read
    back as enabled."""
    lines = _run_player_jq({"loop_mode": "once"})
    assert lines[0] == "once"
    lines = _run_player_jq({"loop": False})
    assert lines[0] == "once"
    lines = _run_player_jq({})
    assert lines[0] == "forever"


def test_player_config_read_honours_a_disabled_info_screen():
    lines = _run_player_jq({"show_info_screen_when_idle": False})
    assert lines[6] == "false"


def test_player_config_read_carries_the_repeat_count():
    lines = _run_player_jq({"loop_mode": "count", "loop_count": 12})
    assert lines[0] == "count"
    assert lines[1] == "12"


def _uncommented(path: Path) -> str:
    lines = [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    return "\n".join(lines)


def test_udev_rule_fires_on_every_hotplug_not_just_the_first():
    """SYSTEMD_WANTS hangs the job off the DRM device unit, which only
    transitions once, so the second display swap never recovered."""
    rule = _uncommented(REPO / "udev" / "99-vlaunch-hdmi.rules")
    assert "SYSTEMD_WANTS" not in rule
    assert "TAG+=" not in rule
    assert "RUN+=" in rule
    assert "--no-block" in rule


def test_mpv_option_probe_does_not_pipe_into_grep():
    """grep -q exits early, mpv dies of SIGPIPE, and pipefail then reports a
    supported option as missing."""
    text = (REPO / "bin" / "player.sh").read_text(encoding="utf-8")
    body = text[text.index("mpv_supports()"):text.index("ARGS=(")]
    code = [line for line in body.splitlines() if not line.lstrip().startswith("#")]
    assert not any("grep" in line for line in code)
    assert any("--list-options" in line for line in code)


def test_player_captures_both_of_mpv_output_streams():
    """mpv logs to stdout, so capturing stderr alone left the DRM diagnostic
    with nothing to match on."""
    text = (REPO / "bin" / "player.sh").read_text(encoding="utf-8")
    assert "&> >(tee -a \"$MPV_LOG\"" in text


def test_a_requested_stop_is_not_reported_as_a_failure():
    text = (REPO / "bin" / "player.sh").read_text(encoding="utf-8")
    assert 'if [[ "$TERMINATED" -eq 1 ]]; then' in text
    assert "stop requested" in text


def test_installer_refuses_to_run_from_the_console_it_takes_over():
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    assert 'CURRENT_TTY="$(tty 2>/dev/null || true)"' in text
    assert '"$CURRENT_TTY" == "/dev/tty1"' in text


def test_sudoers_covers_the_network_and_storage_helpers():
    text = (REPO / "install.sh").read_text(encoding="utf-8")
    assert "Cmnd_Alias VLAUNCH_NET = $DEST/bin/apply-network.sh" in text
    assert "Cmnd_Alias VLAUNCH_DISK = $DEST/bin/storage-helper.sh" in text
    assert "$SYSTEMCTL_BIN --no-block restart vlaunch-web.service" in text


def test_the_privileged_helpers_take_no_arguments():
    """Anything the panel could pass would widen what these can do, so they read
    a staged request instead."""
    for name in ("apply-network.sh", "storage-helper.sh"):
        text = (REPO / "bin" / name).read_text(encoding="utf-8")
        assert "$1" not in text
        assert "$@" not in text
        assert "apply-staged" in text


def test_uninstall_releases_the_external_media_mount():
    text = (REPO / "uninstall.sh").read_text(encoding="utf-8")
    assert "opt-vlaunch-media.mount" in text
    assert "99-vlaunch.yaml" in text


def test_readme_describes_the_ownership_model_that_is_actually_installed():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    installer = (REPO / "install.sh").read_text(encoding="utf-8")
    assert "/var/lib/vlaunch" in readme
    assert "0750 root:vlaunch" in readme or "`0750 root:vlaunch`" in readme
    assert "O_NOFOLLOW" in readme
    # the old sticky bit claim must not outlive the change
    assert "sticky bit" not in readme
    assert "chmod 1775" not in installer


def test_the_console_refuses_a_write_that_came_from_another_site():
    text = (REPO / "app" / "web.py").read_text(encoding="utf-8")
    assert "sec-fetch-site" in text
    assert '"origin"' in text
