"""mpv IPC client plus the privileged service controls the web panel needs."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
from typing import Any

from . import config as cfgmod

log = logging.getLogger("vlaunch.player")

PLAYER_UNIT = "vlaunch-player.service"
WEB_UNIT = "vlaunch-web.service"
IPC_TIMEOUT = 2.0


def _systemctl_path() -> str:
    """Resolve systemctl the same way the installer does.

    The sudoers allowlist names an exact path, so a mismatch between the path
    written there and the path used here silently costs the panel its restart,
    reboot and shutdown buttons. Ubuntu with a merged /usr always has
    /usr/bin/systemctl, which is what the installer writes.
    """
    if os.path.exists("/usr/bin/systemctl"):
        return "/usr/bin/systemctl"
    return shutil.which("systemctl") or "/usr/bin/systemctl"


SYSTEMCTL = _systemctl_path()

STATUS_PROPERTIES = (
    "path",
    "filename",
    "media-title",
    "duration",
    "time-pos",
    "percent-pos",
    "volume",
    "mute",
    "pause",
    "width",
    "height",
    "hwdec-current",
    "video-codec",
    "audio-codec-name",
    "audio-device",
)


class PlayerUnavailable(RuntimeError):
    """The IPC socket is missing or mpv is not answering."""


def _connect() -> socket.socket:
    path = str(cfgmod.socket_path())
    if not os.path.exists(path):
        raise PlayerUnavailable(f"no IPC socket at {path}")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(IPC_TIMEOUT)
    try:
        sock.connect(path)
    except OSError as exc:
        sock.close()
        raise PlayerUnavailable(f"could not connect to {path}: {exc}") from exc
    return sock


def query(commands: list[list[Any]]) -> list[Any]:
    """Send several mpv commands over one connection and collect the answers.

    mpv interleaves asynchronous events with replies, so replies are matched by
    request_id rather than by arrival order.
    """
    if not commands:
        return []
    sock = _connect()
    wanted = {}
    try:
        payload = b""
        for index, command in enumerate(commands, start=1):
            wanted[index] = None
            payload += json.dumps({"command": command, "request_id": index}).encode() + b"\n"
        sock.sendall(payload)

        buffer = b""
        pending = len(commands)
        while pending:
            try:
                chunk = sock.recv(65536)
            except TimeoutError as exc:
                raise PlayerUnavailable("mpv did not answer in time") from exc
            except OSError as exc:
                raise PlayerUnavailable(f"IPC read failed: {exc}") from exc
            if not chunk:
                raise PlayerUnavailable("mpv closed the IPC connection")
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    message = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                request_id = message.get("request_id")
                if request_id in wanted and wanted[request_id] is None:
                    wanted[request_id] = message
                    pending -= 1
    finally:
        sock.close()

    results: list[Any] = []
    for index in range(1, len(commands) + 1):
        message = wanted.get(index) or {}
        results.append(message.get("data") if message.get("error") == "success" else None)
    return results


def get_property(name: str) -> Any:
    return query([["get_property", name]])[0]


def set_property(name: str, value: Any) -> bool:
    try:
        result = query([["set_property", name, value]])
    except PlayerUnavailable as exc:
        log.info("could not set %s: %s", name, exc)
        return False
    return result is not None


def loadfile(path: str) -> bool:
    try:
        query([["loadfile", path, "replace"]])
    except PlayerUnavailable as exc:
        log.info("could not load %s: %s", path, exc)
        return False
    return True


def screenshot(target: str | None = None) -> str | None:
    """Ask mpv for the frame it is showing right now.

    A remote operator standing nowhere near the screen needs to see what is on
    it, not just what the config says should be.
    """
    path = target or str(cfgmod.run_dir() / "frame.jpg")
    try:
        query([["screenshot-to-file", path, "video"]])
    except PlayerUnavailable as exc:
        log.debug("no frame available: %s", exc)
        return None
    if not os.path.exists(path):
        return None
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass
    return path


def status() -> dict[str, Any]:
    """Live player state straight from mpv. Never guessed."""
    data: dict[str, Any] = {"connected": False, "error": None}
    try:
        values = query([["get_property", name] for name in STATUS_PROPERTIES])
    except PlayerUnavailable as exc:
        data["error"] = str(exc)
        return data
    data["connected"] = True
    for name, value in zip(STATUS_PROPERTIES, values, strict=False):
        data[name.replace("-", "_")] = value
    return data


def _systemctl(args: list[str], use_sudo: bool = False) -> subprocess.CompletedProcess[str]:
    cmd = [SYSTEMCTL, *args]
    if use_sudo:
        cmd = ["sudo", "-n", *cmd]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("systemctl %s failed: %s", " ".join(args), exc)
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def unit_state(unit: str = PLAYER_UNIT) -> dict[str, str]:
    if cfgmod.dev_mode():
        return {"active": "dev", "enabled": "dev", "since": ""}
    active = _systemctl(["is-active", unit]).stdout.strip() or "unknown"
    enabled = _systemctl(["is-enabled", unit]).stdout.strip() or "unknown"
    since = ""
    result = _systemctl(["show", unit, "--property=ActiveEnterTimestamp", "--value"])
    if result.returncode == 0:
        since = result.stdout.strip()
    return {"active": active, "enabled": enabled, "since": since}


def restart() -> tuple[bool, str]:
    """Restart the player service. Allowed through the sudoers drop in."""
    if cfgmod.dev_mode():
        log.info("dev mode, pretending to restart the player")
        return True, "dev mode, player not restarted"
    result = _systemctl(["restart", PLAYER_UNIT], use_sudo=True)
    if result.returncode == 0:
        return True, "player restarting"
    return False, (result.stderr or result.stdout or "restart failed").strip()[-300:]


def stop() -> tuple[bool, str]:
    """Stand the player down. Always pair this with start()."""
    if cfgmod.dev_mode():
        return True, "dev mode, player not stopped"
    result = _systemctl(["stop", PLAYER_UNIT], use_sudo=True)
    if result.returncode == 0:
        return True, "player stopped"
    return False, (result.stderr or result.stdout or "stop failed").strip()[-300:]


def start() -> tuple[bool, str]:
    if cfgmod.dev_mode():
        return True, "dev mode, player not started"
    result = _systemctl(["start", PLAYER_UNIT], use_sudo=True)
    if result.returncode == 0:
        return True, "player started"
    return False, (result.stderr or result.stdout or "start failed").strip()[-300:]


def restart_web() -> tuple[bool, str]:
    """Restart the panel itself, used after a port change."""
    if cfgmod.dev_mode():
        return True, "dev mode, panel not restarted"
    # --no-block so systemd owns the job before it kills this process off.
    result = _systemctl(["--no-block", "restart", WEB_UNIT], use_sudo=True)
    if result.returncode == 0:
        return True, "panel restarting"
    return False, (result.stderr or result.stdout or "restart failed").strip()[-300:]


def reboot() -> tuple[bool, str]:
    if cfgmod.dev_mode():
        return True, "dev mode, no reboot"
    result = _systemctl(["reboot"], use_sudo=True)
    if result.returncode == 0:
        return True, "rebooting"
    return False, (result.stderr or "reboot failed").strip()[-300:]


def shutdown() -> tuple[bool, str]:
    if cfgmod.dev_mode():
        return True, "dev mode, no shutdown"
    result = _systemctl(["poweroff"], use_sudo=True)
    if result.returncode == 0:
        return True, "shutting down"
    return False, (result.stderr or "shutdown failed").strip()[-300:]


def journal(unit: str = PLAYER_UNIT, lines: int = 200) -> str:
    """Recent journal for a unit. The vlaunch user is in systemd-journal."""
    if cfgmod.dev_mode():
        return "dev mode, no journal available"
    lines = max(1, min(2000, int(lines)))
    try:
        result = subprocess.run(
            [
                "journalctl",
                "-u",
                unit,
                "-n",
                str(lines),
                "--no-pager",
                "--output=short-iso",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not read the journal: {exc}"
    if result.returncode != 0:
        return (result.stderr or "journalctl failed").strip()
    return result.stdout.strip() or "journal is empty"
