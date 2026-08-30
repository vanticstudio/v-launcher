"""ALSA device discovery, probing, mixer control and selection.

There is no PulseAudio and no PipeWire on the target, so everything here talks
to ALSA directly through aplay, amixer, alsactl and speaker-test.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import config as cfgmod

log = logging.getLogger("vlaunch.audio")

APLAY_RE = re.compile(
    r"^card (?P<ci>\d+): (?P<cid>\S+) \[(?P<cname>[^]]*)\], "
    r"device (?P<di>\d+): (?P<dname>.*?) \[(?P<ddesc>[^]]*)\]\s*$"
)
CARDS_RE = re.compile(
    r"^\s*(?P<ci>\d+)\s*\[(?P<cid>[^]]+)\]:\s*(?P<driver>\S+)\s*-\s*(?P<name>.*)$"
)
SCONTENTS_RE = re.compile(r"^Simple mixer control '(?P<name>.+)',(?P<index>\d+)\s*$")
CAPS_RE = re.compile(r"^\s*Capabilities:\s*(?P<caps>.*)$")

HDMI_HINTS = ("hdmi", "displayport", "display port", " dp ", "dp-")
USB_HINTS = ("usb-audio", "usb audio", "usb")

PROBE_TIMEOUT = 8
COMMAND_TIMEOUT = 10
# HDMI sinks usually refuse 44100. Try 48000 first, then CD rate for analog cards.
PROBE_FORMATS = ("dat", "cd")


@dataclass
class Device:
    """One ALSA playback PCM."""

    card_index: int
    card_id: str
    card_name: str
    device_index: int
    device_name: str
    driver: str = ""
    long_name: str = ""
    kind: str = "analog"
    available: bool = True
    connected: bool | None = None
    note: str = ""
    monitor: str = ""

    @property
    def alsa(self) -> str:
        return f"hw:{self.card_index},{self.device_index}"

    @property
    def label(self) -> str:
        return f"{self.card_name} {self.device_name}".strip()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["alsa"] = self.alsa
        data["label"] = self.label
        return data


@dataclass
class Scan:
    devices: list[Device] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "devices": [d.to_dict() for d in self.devices],
            "errors": list(self.errors),
        }


def _run(cmd: list[str], timeout: int = COMMAND_TIMEOUT) -> subprocess.CompletedProcess[str]:
    """Run a command with a timeout and captured output. Never raises."""
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        log.warning("%s is not installed", cmd[0])
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]} not found")
    except subprocess.TimeoutExpired:
        log.warning("%s timed out after %ss", " ".join(cmd), timeout)
        return subprocess.CompletedProcess(cmd, 124, "", "timed out")
    except OSError as exc:
        log.warning("%s failed to start: %s", cmd[0], exc)
        return subprocess.CompletedProcess(cmd, 126, "", str(exc))


# ---------------------------------------------------------------- parsing


def parse_aplay(text: str) -> list[Device]:
    """Turn `aplay -l` output into candidates."""
    devices: list[Device] = []
    for line in text.splitlines():
        match = APLAY_RE.match(line)
        if not match:
            continue
        devices.append(
            Device(
                card_index=int(match.group("ci")),
                card_id=match.group("cid"),
                card_name=match.group("cname").strip(),
                device_index=int(match.group("di")),
                device_name=match.group("dname").strip(),
            )
        )
    return devices


def parse_cards(text: str) -> dict[int, dict[str, str]]:
    """Turn `/proc/asound/cards` into card index to driver and long name."""
    cards: dict[int, dict[str, str]] = {}
    last_index: int | None = None
    for line in text.splitlines():
        match = CARDS_RE.match(line)
        if match:
            last_index = int(match.group("ci"))
            cards[last_index] = {
                "id": match.group("cid").strip(),
                "driver": match.group("driver").strip(),
                "name": match.group("name").strip(),
                "long_name": "",
            }
            continue
        if last_index is not None and line.strip() and line.startswith(" "):
            if not cards[last_index]["long_name"]:
                cards[last_index]["long_name"] = line.strip()
    return cards


def classify(device: Device, usb_cards: set[int]) -> str:
    """Decide whether a PCM is hdmi, usb or analog. Card 0 is never assumed."""
    haystack = " ".join(
        (device.card_name, device.device_name, device.card_id, device.long_name)
    ).lower()
    if any(hint in haystack for hint in HDMI_HINTS):
        return "hdmi"
    if device.card_index in usb_cards:
        return "usb"
    if device.driver.lower().startswith("usb") or any(hint in haystack for hint in USB_HINTS):
        return "usb"
    return "analog"


def parse_eld(text: str) -> dict[str, str]:
    """Parse one /proc/asound/cardN/eld#x.y file."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            values[parts[0].strip()] = parts[1].strip()
        else:
            values[parts[0].strip()] = ""
    return values


def eld_is_attached(values: dict[str, str]) -> bool:
    present = values.get("monitor_present", "0").strip() in ("1", "true", "True")
    valid = values.get("eld_valid", "0").strip() in ("1", "true", "True")
    return present and valid


# ---------------------------------------------------------------- system reads


def _fixture_dir() -> Path | None:
    override = os.environ.get("VLAUNCH_AUDIO_FIXTURE")
    if override:
        return Path(override)
    if cfgmod.dev_mode():
        return cfgmod.repo_root() / "tests" / "fixtures" / "intel_hdmi_analog"
    return None


def _read_fixture(name: str) -> str | None:
    fixture = _fixture_dir()
    if fixture is None:
        return None
    path = fixture / name
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def read_aplay_text() -> str:
    fixture = _read_fixture("aplay-l.txt")
    if fixture is not None:
        return fixture
    result = _run(["aplay", "-l"])
    if result.returncode != 0 and not result.stdout.strip():
        log.warning("aplay -l returned %s: %s", result.returncode, result.stderr.strip())
    return result.stdout


def read_cards_text() -> str:
    fixture = _read_fixture("cards.txt")
    if fixture is not None:
        return fixture
    try:
        return Path("/proc/asound/cards").read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("could not read /proc/asound/cards: %s", exc)
        return ""


def usb_card_indexes() -> set[int]:
    """Cards whose sysfs parent is on the USB bus."""
    fixture = _read_fixture("usb-cards.json")
    if fixture is not None:
        try:
            return {int(i) for i in json.loads(fixture)}
        except (ValueError, json.JSONDecodeError):
            return set()
    found: set[int] = set()
    base = Path("/sys/class/sound")
    if not base.exists():
        return found
    for entry in sorted(base.glob("card*")):
        name = entry.name
        if not name.startswith("card") or not name[4:].isdigit():
            continue
        index = int(name[4:])
        try:
            subsystem = (entry / "device" / "subsystem").resolve().name
        except OSError:
            subsystem = ""
        if subsystem == "usb" or (entry / "device" / "idVendor").exists():
            found.add(index)
        elif Path(f"/proc/asound/card{index}/usbid").exists():
            found.add(index)
    return found


def card_eld(card_index: int) -> list[dict[str, str]]:
    """ELD blocks for a card, ordered by pin. Empty when the card has none."""
    fixture = _read_fixture(f"eld-card{card_index}.json")
    if fixture is not None:
        try:
            return list(json.loads(fixture))
        except (ValueError, json.JSONDecodeError):
            return []
    base = Path(f"/proc/asound/card{card_index}")
    if not base.exists():
        return []
    blocks: list[dict[str, str]] = []
    for path in sorted(base.glob("eld#*")):
        try:
            blocks.append(parse_eld(path.read_text(encoding="utf-8", errors="replace")))
        except OSError as exc:
            log.debug("could not read %s: %s", path, exc)
    return blocks


def drm_connected() -> tuple[int, int]:
    """Count connected and total display connectors. Used as a coarse signal."""
    fixture = _read_fixture("drm.json")
    if fixture is not None:
        try:
            data = json.loads(fixture)
            return int(data.get("connected", 0)), int(data.get("total", 0))
        except (ValueError, json.JSONDecodeError, AttributeError):
            return 0, 0
    connected = 0
    total = 0
    base = Path("/sys/class/drm")
    if not base.exists():
        return 0, 0
    for path in sorted(base.glob("card*-*/status")):
        try:
            status = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        total += 1
        if status == "connected":
            connected += 1
    return connected, total


# ---------------------------------------------------------------- probing


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _probe_result(device: str) -> tuple[bool, str]:
    """Write a second of silence to a device and report whether it opened."""
    fixture = _read_fixture("probe.json")
    if fixture is not None:
        try:
            table = json.loads(fixture)
        except (ValueError, json.JSONDecodeError):
            table = {}
        entry = table.get(device, True)
        if isinstance(entry, bool):
            return entry, "" if entry else "fixture says unavailable"
        return bool(entry.get("ok", True)), str(entry.get("note", ""))
    if cfgmod.dev_mode():
        return True, "dev mode, not probed"

    last_error = ""
    # hw: is the raw device with no conversion, so a card that only speaks
    # S32_LE (plenty of class compliant USB interfaces do) refuses both of these
    # even though mpv opens it happily. plughw: converts, so a failure there is
    # a real one. The player is still handed the plain hw: name.
    for target in (device, f"plug{device}"):
        for fmt in PROBE_FORMATS:
            result = _run(
                ["aplay", "-D", target, "-f", fmt, "-d", "1", "-q", "/dev/zero"],
                timeout=PROBE_TIMEOUT,
            )
            if result.returncode == 0:
                return True, ""
            last_error = _last_line(result.stderr) or f"exit {result.returncode}"
            if "busy" in last_error.lower():
                return False, last_error
    return False, last_error


def probe(device: Device, in_use: str | None = None) -> None:
    """Fill in availability for one device."""
    ok, note = _probe_result(device.alsa)
    if not ok and in_use == device.alsa and "busy" in note.lower():
        # The running player holds the device, which proves it works.
        device.available = True
        device.note = "in use by the player"
        return
    device.available = ok
    device.note = note


# ---------------------------------------------------------------- discovery


def discover(do_probe: bool = True, in_use: str | None = None) -> Scan:
    """Full device list with class, availability and display attachment."""
    scan = Scan()
    aplay_text = read_aplay_text()
    devices = parse_aplay(aplay_text)
    if not devices:
        if "no soundcards" in aplay_text.lower() or not aplay_text.strip():
            scan.errors.append("no ALSA playback devices found")
        else:
            scan.errors.append("could not parse the aplay device list")
        return scan

    cards = parse_cards(read_cards_text())
    usb_cards = usb_card_indexes()
    connected_connectors, total_connectors = drm_connected()

    eld_cache: dict[int, list[dict[str, str]]] = {}
    hdmi_seen: dict[int, int] = {}

    for device in devices:
        card = cards.get(device.card_index, {})
        device.driver = card.get("driver", "")
        device.long_name = card.get("long_name", "") or card.get("name", "")
        if card.get("name") and not device.card_name:
            device.card_name = card["name"]
        device.kind = classify(device, usb_cards)

        if device.kind == "hdmi":
            if device.card_index not in eld_cache:
                eld_cache[device.card_index] = card_eld(device.card_index)
            blocks = eld_cache[device.card_index]
            position = hdmi_seen.get(device.card_index, 0)
            hdmi_seen[device.card_index] = position + 1
            if position < len(blocks):
                block = blocks[position]
                device.connected = eld_is_attached(block)
                device.monitor = block.get("monitor_name", "")
            elif blocks:
                device.connected = any(eld_is_attached(b) for b in blocks)
            elif total_connectors:
                device.connected = connected_connectors > 0
            else:
                device.connected = None

        if do_probe:
            probe(device, in_use=in_use)

    scan.devices = devices
    return scan


def rank_key(device: Device, priority: list[str]) -> tuple[int, int, int, int]:
    """Lower sorts better."""
    try:
        class_rank = priority.index(device.kind)
    except ValueError:
        class_rank = len(priority)
    # Unknown attachment sits between connected and known disconnected.
    if device.connected is True:
        attach_rank = 0
    elif device.connected is None:
        attach_rank = 1
    else:
        attach_rank = 2
    return (class_rank, attach_rank, device.card_index, device.device_index)


def select(scan: Scan, priority: list[str]) -> Device | None:
    """Pick the best available device by class priority then attachment."""
    usable = [d for d in scan.devices if d.available]
    if not usable:
        return None
    return sorted(usable, key=lambda d: rank_key(d, priority))[0]


def resolve(cfg: dict[str, Any] | None = None, do_probe: bool = True) -> dict[str, Any]:
    """Work out which device the player should use right now."""
    cfg = cfg or cfgmod.load()
    scan = discover(do_probe=do_probe, in_use=current_device())
    result: dict[str, Any] = {
        "mode": cfg["audio_mode"],
        "configured": cfg["audio_device"],
        "device": None,
        "kind": None,
        "reason": "",
        "scan": scan.to_dict(),
    }

    if cfg["audio_mode"] == "manual" and cfg["audio_device"]:
        wanted = cfg["audio_device"]
        match = next((d for d in scan.devices if d.alsa == wanted), None)
        result["device"] = wanted
        result["kind"] = match.kind if match else None
        if match is None:
            result["reason"] = "manual device is not in the current device list"
        elif not match.available:
            result["reason"] = f"manual device did not open: {match.note}"
        else:
            result["reason"] = "manual selection"
        return result

    chosen = select(scan, cfg["audio_priority"])
    if chosen is None:
        result["reason"] = "no usable playback device found"
        return result
    result["device"] = chosen.alsa
    result["kind"] = chosen.kind
    result["reason"] = f"auto picked {chosen.kind} device {chosen.label}"
    return result


# ---------------------------------------------------------------- mixer


def parse_scontents(text: str) -> list[tuple[str, int, set[str]]]:
    """Parse `amixer scontents` into control name, index and capabilities."""
    controls: list[tuple[str, int, set[str]]] = []
    name: str | None = None
    index = 0
    for line in text.splitlines():
        header = SCONTENTS_RE.match(line)
        if header:
            name = header.group("name")
            index = int(header.group("index"))
            controls.append((name, index, set()))
            continue
        caps = CAPS_RE.match(line)
        if caps and controls:
            last_name, last_index, _ = controls[-1]
            controls[-1] = (last_name, last_index, set(caps.group("caps").split()))
    return controls


def playback_controls(controls: list[tuple[str, int, set[str]]]) -> list[tuple[str, int, set[str]]]:
    """Only controls that touch playback. Capture gains stay untouched."""
    keep = []
    for name, index, caps in controls:
        if any(cap.startswith("pvolume") or cap.startswith("pswitch") for cap in caps):
            keep.append((name, index, caps))
        elif not caps and "capture" not in name.lower():
            # Some drivers report no capability line at all.
            keep.append((name, index, caps))
    return keep


def maximise_card(card_index: int) -> list[str]:
    """Push every playback control on a card to full and unmute it.

    HDMI cards commonly have a switch and no volume at all, which is normal and
    must not read as a failure.
    """
    messages: list[str] = []
    if cfgmod.dev_mode():
        return ["dev mode, mixer untouched"]

    result = _run(["amixer", "-c", str(card_index), "scontents"])
    controls = playback_controls(parse_scontents(result.stdout))
    if not controls:
        fallback = _run(["amixer", "-c", str(card_index), "scontrols"])
        controls = [
            (m.group(1), int(m.group(2)), set())
            for m in (
                re.match(r"Simple mixer control '(.+)',(\d+)", line)
                for line in fallback.stdout.splitlines()
            )
            if m
        ]
    if not controls:
        return [f"card {card_index} exposes no simple mixer controls"]

    for name, index, caps in controls:
        target = f"{name},{index}"
        attempts: list[list[str]] = []
        if any(cap.startswith("pvolume") for cap in caps) and any(
            cap.startswith("pswitch") for cap in caps
        ):
            attempts.append(["100%", "unmute"])
        if any(cap.startswith("pvolume") for cap in caps):
            attempts.append(["100%"])
        if any(cap.startswith("pswitch") for cap in caps):
            attempts.append(["unmute"])
            attempts.append(["on"])
        if not caps:
            attempts = [["100%", "unmute"], ["unmute"], ["on"], ["100%"]]

        applied = False
        for args in attempts:
            outcome = _run(["amixer", "-q", "-c", str(card_index), "sset", target, *args])
            if outcome.returncode == 0:
                messages.append(f"{target} set {' '.join(args)}")
                applied = True
                break
        if not applied:
            messages.append(f"{target} could not be changed")
    return messages


def _alsactl_path() -> str:
    """Resolve alsactl the way the installer wrote it into the sudoers file."""
    if os.path.exists("/usr/sbin/alsactl"):
        return "/usr/sbin/alsactl"
    return shutil.which("alsactl") or "/usr/sbin/alsactl"


def store_state() -> bool:
    """Persist the mixer state so it survives a reboot."""
    if cfgmod.dev_mode():
        return True
    result = _run(["alsactl", "store"])
    if result.returncode != 0:
        # Unprivileged callers cannot write the state file, so retry through the
        # one sudoers entry that allows it. Still not fatal if that fails.
        result = _run(["sudo", "-n", _alsactl_path(), "store"])
    if result.returncode != 0:
        log.warning("alsactl store failed: %s", (result.stderr or "").strip())
        return False
    return True


def _speaker_test(device: str) -> subprocess.CompletedProcess[str]:
    # plughw for the same reason the probe uses it: speaker-test asks for
    # S16_LE and a 24 bit interface would refuse the raw device.
    return _run(
        ["speaker-test", "-D", f"plug{device}", "-c", "2", "-t", "sine", "-f", "1000", "-l", "1"],
        timeout=15,
    )


def test_tone(device: str, interrupt: bool = False) -> tuple[bool, str]:
    """One second of 1 kHz sine at whatever the mixer is set to.

    While a video is playing mpv holds the output, so the tone can only be
    played by standing the player down for a moment. That is the operator's
    call, hence the flag, and the player is always brought back.
    """
    if not cfgmod.ALSA_DEVICE_RE.match(device or ""):
        return False, "device name rejected"
    if cfgmod.dev_mode():
        return True, "dev mode, no tone played"

    result = _speaker_test(device)
    if result.returncode == 0:
        return True, "tone played"

    output = f"{result.stderr or ''}\n{result.stdout or ''}".lower()
    if "busy" not in output:
        return False, (result.stderr or result.stdout or "speaker-test failed").strip()[-300:]

    if not interrupt:
        return (
            False,
            "the player is using that output, "
            "stop playback for a moment to hear the tone",
        )

    from . import player as playermod

    stopped, message = playermod.stop()
    if not stopped:
        return False, f"could not pause playback: {message}"
    try:
        retry = _speaker_test(device)
    finally:
        # The screen is dark until this runs, so it runs no matter what.
        playermod.start()
    if retry.returncode == 0:
        return True, "tone played, playback resumed"
    return False, (retry.stderr or retry.stdout or "speaker-test failed").strip()[-300:]


# ---------------------------------------------------------------- runtime state


def write_state(payload: dict[str, Any]) -> None:
    """Record what the player actually resolved, for the web panel to show."""
    cfgmod.ensure_run_dir()
    path = cfgmod.state_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        os.chmod(path, 0o664)
    except OSError as exc:
        log.warning("could not write %s: %s", path, exc)


def read_state() -> dict[str, Any]:
    try:
        return json.loads(cfgmod.state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("could not read runtime state: %s", exc)
        return {}


def current_device() -> str | None:
    state = read_state()
    device = state.get("device")
    return device if isinstance(device, str) else None


def apply(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the device, force the mixer wide open, record the result."""
    cfg = cfg or cfgmod.load()
    resolved = resolve(cfg)
    device = resolved["device"]

    if device:
        card = device.split(":", 1)[-1].split(",")[0]
        if card.isdigit():
            for message in maximise_card(int(card)):
                log.info("mixer: %s", message)
            store_state()
    else:
        log.error("audio: %s", resolved["reason"] or "no device")

    resolved["applied_at"] = int(time.time())
    write_state(resolved)
    return resolved


# ---------------------------------------------------------------- cli


def main(argv: list[str] | None = None) -> int:
    cfgmod.init_logging()
    parser = argparse.ArgumentParser(prog="app.audio", description="ALSA helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="print discovered devices as JSON")
    sub.add_parser("apply", help="select device, open the mixer, print the device")
    sub.add_parser("resolve", help="print the device that would be used")
    tone = sub.add_parser("test", help="play a test tone")
    tone.add_argument("device")
    maxvol = sub.add_parser("maxvol", help="force one card to full volume")
    maxvol.add_argument("card", type=int)

    args = parser.parse_args(argv)

    if args.command == "list":
        print(json.dumps(discover().to_dict(), indent=2))
        return 0
    if args.command == "resolve":
        result = resolve()
        if not result["device"]:
            log.error("%s", result["reason"])
            return 3
        print(result["device"])
        return 0
    if args.command == "apply":
        result = apply()
        log.info("audio: %s", result["reason"])
        if not result["device"]:
            return 3
        print(result["device"])
        return 0
    if args.command == "test":
        ok, message = test_tone(args.device)
        log.info("test tone: %s", message)
        return 0 if ok else 1
    if args.command == "maxvol":
        for message in maximise_card(args.card):
            log.info("mixer: %s", message)
        store_state()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
