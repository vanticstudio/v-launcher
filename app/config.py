"""Load, validate and atomically save the appliance configuration.

A half written config file bricks the box on next boot, so every write goes to a
temp file in the same directory and is then moved into place with os.replace.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("vlaunch.config")

# Keys accepted from older config files and folded into the current schema.
LEGACY_KEYS = ("loop",)

AUDIO_CLASSES = ("hdmi", "usb", "analog")
AUDIO_MODES = ("auto", "manual")
HWDEC_VALUES = ("auto", "auto-safe", "auto-copy", "vaapi", "vaapi-copy", "no")
LOOP_MODES = ("forever", "count", "once")
NETWORK_METHODS = ("dhcp", "static")

# Ports below 1024 need privileges the panel does not have, so binding one would
# leave the box with no console at all.
MIN_PORT = 1024
MAX_PORT = 65535

INTERFACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$")
HOSTNAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# ALSA device strings are pasted straight into an mpv argument, so keep the
# accepted character set tight rather than trusting whatever lands in the file.
ALSA_DEVICE_RE = re.compile(r"^[A-Za-z0-9_.,:=+-]{1,64}$")

NETWORK_DEFAULTS: dict[str, Any] = {
    "managed": False,
    "interface": None,
    "method": "dhcp",
    "address": None,
    "gateway": None,
    "nameservers": [],
}

DEFAULTS: dict[str, Any] = {
    "brand_name": "Vantic Professional Services",
    "active_media": None,
    "loop_mode": "forever",
    "loop_count": 3,
    "volume": 100,
    "audio_mode": "auto",
    "audio_device": None,
    "audio_priority": ["hdmi", "usb", "analog"],
    "hwdec": "auto",
    "mute_on_boot": False,
    "web_port": 7777,
    "auth_token": None,
    "show_info_screen_when_idle": True,
    "network": dict(NETWORK_DEFAULTS),
}


def dev_mode() -> bool:
    """True when running from the repo instead of the installed appliance."""
    return os.environ.get("VLAUNCH_DEV") == "1"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def root() -> Path:
    """Directory that holds config.json, media and the venv."""
    override = os.environ.get("VLAUNCH_ROOT")
    if override:
        return Path(override)
    if dev_mode():
        return repo_root()
    return Path("/opt/vlaunch")


def media_dir() -> Path:
    return root() / "media"


def state_dir() -> Path:
    """Where the panel keeps the state it owns.

    Deliberately not inside /opt/vlaunch. The panel has to be able to create a
    temporary file next to config.json to write it atomically, and a directory
    the panel can create files in is a directory it can drop a module into. The
    helpers run python from /opt/vlaunch, which puts that directory first on
    sys.path, so a writable /opt/vlaunch would turn every sudo entry into a root
    shell. The installer leaves a symlink at /opt/vlaunch/config.json so the
    documented path still works.
    """
    override = os.environ.get("VLAUNCH_STATE_DIR")
    if override:
        return Path(override)
    if dev_mode() or os.environ.get("VLAUNCH_ROOT"):
        return root()
    return Path("/var/lib/vlaunch")


def config_path() -> Path:
    return state_dir() / "config.json"


def default_config_path() -> Path:
    return repo_root() / "config" / "default.json"


def run_dir() -> Path:
    """Volatile runtime directory. Cleared on every boot, which is the point."""
    override = os.environ.get("VLAUNCH_RUN_DIR")
    if override:
        return Path(override)
    if dev_mode():
        return root() / ".run"
    return Path("/run/vlaunch")


def panel_dir() -> Path:
    """The one place inside the runtime directory the panel may write.

    Everything else in /run/vlaunch is written by root, and the panel has no
    write permission there, so it cannot swap a root written filename for a
    symlink pointing at something that matters.
    """
    return run_dir() / "panel"


def socket_path() -> Path:
    return run_dir() / "mpv.sock"


def state_path() -> Path:
    return run_dir() / "state.json"


def ensure_run_dir() -> Path:
    """Create the runtime directory if it is missing. Never fatal."""
    path = run_dir()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("could not create runtime directory %s: %s", path, exc)
    return path


def ensure_panel_dir() -> Path:
    """Create the panel's own runtime directory. Never fatal."""
    path = panel_dir()
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError as exc:
        log.warning("could not create panel directory %s: %s", path, exc)
    return path


def read_staged(path: Path) -> Any:
    """Read a request the panel staged, as root, without following a symlink.

    The panel owns the directory this sits in, so the final component is the one
    thing it could point somewhere else. O_NOFOLLOW closes that.
    """
    handle = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(handle, encoding="utf-8") as stream:
        return json.load(stream)


def init_logging(name: str = "vlaunch") -> None:
    """Plain stderr logging. systemd captures it into the journal."""
    level = logging.DEBUG if os.environ.get("VLAUNCH_DEBUG") == "1" else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger(name).setLevel(level)


def _as_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false", "1", "0", "yes", "no"):
        return value.lower() in ("true", "1", "yes")
    return fallback


def _as_int(value: Any, fallback: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def _clean_media_name(value: Any, warnings: list[str]) -> str | None:
    """Media names are bare filenames. Anything with a path in it is rejected."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        warnings.append("active_media was not a string, cleared")
        return None
    name = value.strip()
    if "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        warnings.append(f"active_media {name!r} is not a plain filename, cleared")
        return None
    return name


def _clean_priority(value: Any, warnings: list[str]) -> list[str]:
    if value is None:
        return list(DEFAULTS["audio_priority"])
    if not isinstance(value, list):
        warnings.append("audio_priority was not a list, using default")
        return list(DEFAULTS["audio_priority"])
    seen: list[str] = []
    for item in value:
        if isinstance(item, str) and item in AUDIO_CLASSES and item not in seen:
            seen.append(item)
    for item in AUDIO_CLASSES:
        if item not in seen:
            seen.append(item)
    if seen != value:
        log.debug("audio_priority normalised to %s", seen)
    return seen


def _clean_device(value: Any, warnings: list[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not ALSA_DEVICE_RE.match(value.strip()):
        warnings.append(f"audio_device {value!r} is not a usable ALSA name, cleared")
        return None
    return value.strip()


def _clean_token(value: Any, warnings: list[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    token = value.strip()
    if len(token) > 128:
        warnings.append("auth_token was too long, truncated to 128 characters")
        token = token[:128]
    return token


def _clean_nameservers(value: Any, warnings: list[str]) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        value = [part for part in re.split(r"[,\s]+", value) if part]
    if not isinstance(value, list):
        warnings.append("nameservers was not a list, cleared")
        return []
    cleaned: list[str] = []
    for item in value[:4]:
        try:
            address = ipaddress.ip_address(str(item).strip())
        except ValueError:
            warnings.append(f"nameserver {item!r} is not an IP address, dropped")
            continue
        if address.version != 4:
            warnings.append(f"nameserver {item!r} is not IPv4, dropped")
            continue
        if str(address) not in cleaned:
            cleaned.append(str(address))
    return cleaned


def validate_network(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Clean one network block. A bad value falls back to DHCP rather than to
    something that would take the box off the network."""
    warnings: list[str] = []
    net = dict(NETWORK_DEFAULTS)
    if not isinstance(raw, dict):
        if raw is not None:
            warnings.append("network settings were not an object, using DHCP")
        return net, warnings

    net["managed"] = _as_bool(raw.get("managed"), False)

    interface = raw.get("interface")
    if isinstance(interface, str) and INTERFACE_RE.match(interface.strip()):
        net["interface"] = interface.strip()
    elif interface not in (None, ""):
        warnings.append(f"interface {interface!r} is not a usable name, cleared")

    method = raw.get("method", "dhcp")
    if method not in NETWORK_METHODS:
        if method is not None:
            warnings.append(f"network method {method!r} unknown, falling back to dhcp")
        method = "dhcp"
    net["method"] = method

    address = raw.get("address")
    if isinstance(address, str) and address.strip():
        try:
            text = address.strip()
            # ip_interface defaults a bare address to /32, which is never what
            # anyone means for a box on an office network, so insist on a prefix.
            if "/" not in text:
                raise ValueError("no prefix")
            parsed = ipaddress.ip_interface(text)
            if parsed.version != 4:
                raise ValueError("not IPv4")
            net["address"] = str(parsed)
        except ValueError:
            warnings.append(f"address {address!r} is not an IPv4 address with a prefix, cleared")

    gateway = raw.get("gateway")
    if isinstance(gateway, str) and gateway.strip():
        try:
            parsed_gw = ipaddress.ip_address(gateway.strip())
            if parsed_gw.version != 4:
                raise ValueError("not IPv4")
            net["gateway"] = str(parsed_gw)
        except ValueError:
            warnings.append(f"gateway {gateway!r} is not an IPv4 address, cleared")

    net["nameservers"] = _clean_nameservers(raw.get("nameservers"), warnings)

    if net["method"] == "static" and not (net["address"] and net["interface"]):
        warnings.append("static addressing needs an interface and an address, falling back to dhcp")
        net["method"] = "dhcp"
    if net["method"] == "dhcp":
        net["address"] = None
        net["gateway"] = None
    if not net["managed"]:
        # Nothing is written to netplan until the console takes the interface over.
        net["method"] = net["method"] if net["interface"] else "dhcp"
    return net, warnings


def _clean_loop(raw: dict[str, Any], warnings: list[str]) -> tuple[str, int]:
    mode = raw.get("loop_mode")
    if mode not in LOOP_MODES:
        if "loop" in raw and mode is None:
            # Configs written before loop modes existed carried a plain boolean.
            mode = "forever" if _as_bool(raw.get("loop"), True) else "once"
        else:
            if mode is not None:
                warnings.append(f"loop_mode {mode!r} unknown, looping forever")
            mode = "forever"
    count = _as_int(raw.get("loop_count"), DEFAULTS["loop_count"], 1, 9999)
    return mode, count


def validate(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Coerce anything into a usable config. Returns the config and warnings."""
    warnings: list[str] = []
    cfg = dict(DEFAULTS)
    if not isinstance(raw, dict):
        warnings.append("config was not a JSON object, using defaults")
        return cfg, warnings

    for key in raw:
        if key not in DEFAULTS and key not in LEGACY_KEYS:
            warnings.append(f"unknown config key {key!r} ignored")

    brand = raw.get("brand_name", DEFAULTS["brand_name"])
    cfg["brand_name"] = brand.strip()[:64] if isinstance(brand, str) and brand.strip() else "SET_ME"
    cfg["active_media"] = _clean_media_name(raw.get("active_media"), warnings)
    cfg["loop_mode"], cfg["loop_count"] = _clean_loop(raw, warnings)
    cfg["volume"] = _as_int(raw.get("volume"), DEFAULTS["volume"], 0, 100)

    mode = raw.get("audio_mode", DEFAULTS["audio_mode"])
    if mode not in AUDIO_MODES:
        if mode is not None:
            warnings.append(f"audio_mode {mode!r} unknown, falling back to auto")
        mode = "auto"
    cfg["audio_mode"] = mode

    cfg["audio_device"] = _clean_device(raw.get("audio_device"), warnings)
    if cfg["audio_mode"] == "manual" and cfg["audio_device"] is None:
        warnings.append("audio_mode was manual with no device, falling back to auto")
        cfg["audio_mode"] = "auto"

    cfg["audio_priority"] = _clean_priority(raw.get("audio_priority"), warnings)

    hwdec = raw.get("hwdec", DEFAULTS["hwdec"])
    if hwdec not in HWDEC_VALUES:
        if hwdec is not None:
            warnings.append(f"hwdec {hwdec!r} unknown, falling back to auto")
        hwdec = "auto"
    cfg["hwdec"] = hwdec

    cfg["mute_on_boot"] = _as_bool(raw.get("mute_on_boot"), DEFAULTS["mute_on_boot"])
    cfg["web_port"] = _as_int(raw.get("web_port"), DEFAULTS["web_port"], MIN_PORT, MAX_PORT)
    cfg["auth_token"] = _clean_token(raw.get("auth_token"), warnings)
    cfg["show_info_screen_when_idle"] = _as_bool(
        raw.get("show_info_screen_when_idle"), DEFAULTS["show_info_screen_when_idle"]
    )
    network, network_warnings = validate_network(raw.get("network"))
    cfg["network"] = network
    warnings.extend(network_warnings)
    return cfg, warnings


def _quarantine(path: Path) -> None:
    """Move a broken config aside so the next save starts from a clean slate.

    A rename, not a copy. Copying leaves the broken file in place, so every
    subsequent read quarantines it again: with the panel polling every two
    seconds that fills the directory and the journal for as long as anyone has
    the console open.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.corrupt-{stamp}")
    try:
        os.replace(path, target)
        log.error("corrupt config moved to %s, defaults are in use", target)
        return
    except OSError as exc:
        log.debug("could not move the corrupt config aside: %s", exc)

    # A root owned file in a sticky directory cannot be renamed by the panel
    # user. Copy it instead so at least the accumulation is bounded per second.
    try:
        shutil.copy2(path, target)
        log.error("corrupt config copied to %s, defaults are in use", target)
    except OSError as exc:
        log.error("could not preserve the corrupt config: %s", exc)


def load() -> dict[str, Any]:
    """Read config.json. A missing or corrupt file yields working defaults."""
    path = config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.info("no config at %s, using defaults", path)
        return dict(DEFAULTS)
    except OSError as exc:
        log.error("could not read %s: %s, using defaults", path, exc)
        return dict(DEFAULTS)

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        log.error("config at %s is not valid JSON (%s), using defaults", path, exc)
        _quarantine(path)
        return dict(DEFAULTS)

    cfg, warnings = validate(raw)
    for warning in warnings:
        log.warning("config: %s", warning)
    return cfg


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate then write atomically. Returns the config that was written."""
    clean, warnings = validate(cfg)
    for warning in warnings:
        log.warning("config: %s", warning)

    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(clean, indent=2, sort_keys=False) + "\n"

    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".config.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)

    _fsync_dir(path.parent)
    return clean


def _fsync_dir(path: Path) -> None:
    """Make the rename itself durable. Cheap insurance against a power cut."""
    try:
        fd = os.open(str(path), os.O_DIRECTORY)
    except OSError as exc:
        log.debug("could not open %s for fsync: %s", path, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        log.debug("could not fsync %s: %s", path, exc)
    finally:
        os.close(fd)


def update(**changes: Any) -> dict[str, Any]:
    """Read, apply changes, write back."""
    cfg = load()
    cfg.update(changes)
    return save(cfg)


def install_default_if_missing() -> bool:
    """Seed config.json from config/default.json. Never clobbers an existing one."""
    path = config_path()
    if path.exists():
        return False
    try:
        raw = json.loads(default_config_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read packaged defaults (%s), using built in values", exc)
        raw = dict(DEFAULTS)
    save(raw)
    return True
