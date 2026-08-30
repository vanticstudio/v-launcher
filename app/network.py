"""Interface discovery and netplan management for the console.

Ubuntu Server configures networking with netplan, so the console writes exactly
one netplan file and never touches the ones the image shipped with. Everything
that needs root goes through bin/apply-network.sh, which re-reads and re-checks
the request rather than trusting arguments handed to it.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import config as cfgmod

log = logging.getLogger("vlaunch.network")

NETPLAN_DIR = Path("/etc/netplan")
MANAGED_FILE = NETPLAN_DIR / "99-vlaunch.yaml"
REQUEST_FILE = "network-request.json"
COMMAND_TIMEOUT = 30
APPLY_TIMEOUT = 90

# Interfaces the console will never offer to manage.
SKIP_PREFIXES = ("lo", "docker", "veth", "br-", "virbr", "tap", "tun", "wg", "zt")


@dataclass
class Interface:
    """One physical network port as the console presents it."""

    name: str
    mac: str = ""
    state: str = "unknown"
    carrier: bool = False
    wired: bool = True
    addresses: list[str] = field(default_factory=list)
    gateway: str | None = None
    speed: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run(cmd: list[str], timeout: int = COMMAND_TIMEOUT) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]} not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 126, "", str(exc))


def request_path() -> Path:
    return cfgmod.panel_dir() / REQUEST_FILE


def helper_path() -> Path:
    return cfgmod.root() / "bin" / "apply-network.sh"


# ---------------------------------------------------------------- discovery


def _fixture(name: str) -> str | None:
    override = os.environ.get("VLAUNCH_NETWORK_FIXTURE")
    if not override:
        return None
    try:
        return (Path(override) / name).read_text(encoding="utf-8")
    except OSError:
        return None


def _default_gateways() -> dict[str, str]:
    """Map interface name to the default gateway currently in the route table."""
    fixture = _fixture("route.json")
    raw = fixture if fixture is not None else _run(["ip", "-j", "route", "show", "default"]).stdout
    gateways: dict[str, str] = {}
    try:
        for route in json.loads(raw or "[]"):
            device = route.get("dev")
            via = route.get("gateway")
            if device and via and device not in gateways:
                gateways[device] = via
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass
    return gateways


def _link_speed(name: str) -> str:
    try:
        value = Path(f"/sys/class/net/{name}/speed").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not value.lstrip("-").isdigit() or int(value) <= 0:
        return ""
    return f"{int(value)} Mbps"


def interfaces() -> list[Interface]:
    """Every wired interface worth showing, newest kernel naming included."""
    fixture = _fixture("addr.json")
    raw = fixture if fixture is not None else _run(["ip", "-j", "addr"]).stdout
    try:
        entries = json.loads(raw or "[]")
    except json.JSONDecodeError:
        log.warning("could not parse the interface list")
        return []

    gateways = _default_gateways()
    found: list[Interface] = []
    for entry in entries:
        name = entry.get("ifname", "")
        if not name or name.startswith(SKIP_PREFIXES):
            continue
        addresses = [
            f"{info.get('local')}/{info.get('prefixlen')}"
            for info in entry.get("addr_info", [])
            if info.get("family") == "inet" and info.get("local")
        ]
        found.append(
            Interface(
                name=name,
                mac=entry.get("address", ""),
                state=entry.get("operstate", "unknown").lower(),
                carrier="LOWER_UP" in entry.get("flags", []),
                wired=is_wired(name),
                addresses=addresses,
                gateway=gateways.get(name),
                speed=_link_speed(name) if fixture is None else "",
            )
        )
    found.sort(key=lambda i: (not i.carrier, i.name))
    return found


def nameservers_in_use() -> list[str]:
    """Resolvers the box is actually using right now."""
    fixture = _fixture("resolv.conf")
    text = fixture
    if text is None:
        for candidate in ("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf"):
            try:
                text = Path(candidate).read_text(encoding="utf-8")
                break
            except OSError:
                continue
    found: list[str] = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver" and parts[1] not in found:
            found.append(parts[1])
    return found


def status() -> dict[str, Any]:
    """Everything the network view needs in one call."""
    cfg = cfgmod.load()
    found = interfaces()
    return {
        "hostname": socket.gethostname(),
        "interfaces": [i.to_dict() for i in found],
        "nameservers": nameservers_in_use(),
        "config": cfg["network"],
        "web_port": cfg["web_port"],
        "managed_file": str(MANAGED_FILE),
        "managed_file_present": MANAGED_FILE.exists(),
        "netplan_available": shutil.which("netplan") is not None,
    }


# ---------------------------------------------------------------- netplan


def render_netplan(net: dict[str, Any]) -> str:
    """Build the one netplan file the console owns.

    Written by hand rather than through a YAML library because the shape is
    fixed, every value has already been validated, and a wrong dependency here
    would be one more thing to install on a box that may never see the internet.
    """
    name = net["interface"]
    if not name or not cfgmod.INTERFACE_RE.match(name):
        raise ValueError("interface name is not usable")

    lines = [
        "# Managed by the Vantic video launcher console.",
        "# Changes made here are replaced whenever the console applies settings.",
        "network:",
        "  version: 2",
        "  ethernets:",
        f"    {name}:",
    ]
    if net["method"] == "dhcp":
        lines.append("      dhcp4: true")
        lines.append("      dhcp6: false")
        return "\n".join(lines) + "\n"

    address = ipaddress.ip_interface(net["address"])
    lines.append("      dhcp4: false")
    lines.append("      dhcp6: false")
    lines.append("      addresses:")
    lines.append(f"        - {address}")
    if net["gateway"]:
        gateway = ipaddress.ip_address(net["gateway"])
        lines.append("      routes:")
        lines.append("        - to: default")
        lines.append(f"          via: {gateway}")
    if net["nameservers"]:
        lines.append("      nameservers:")
        lines.append("        addresses:")
        for server in net["nameservers"]:
            lines.append(f"          - {ipaddress.ip_address(server)}")
    return "\n".join(lines) + "\n"


def is_wired(name: str) -> bool:
    """Wireless interfaces need a wifis block with credentials, which this
    appliance deliberately does not do. They are shown but never configured."""
    return not name.startswith(("wl", "wlan", "wlp"))


def preflight(net: dict[str, Any], available: list[str] | None = None) -> list[str]:
    """Problems worth stopping for, in plain words."""
    problems: list[str] = []
    names = available if available is not None else [i.name for i in interfaces()]
    if not net.get("interface"):
        problems.append("Choose which network port to configure.")
    elif names and net["interface"] not in names:
        problems.append(f"There is no interface called {net['interface']} on this box.")
    elif not is_wired(net["interface"]):
        problems.append(
            f"{net['interface']} is a wireless adapter. "
            "This appliance is configured over a wired connection only."
        )

    if net.get("method") == "static":
        if not net.get("address"):
            problems.append(
                "A static address needs an IP address and a prefix, such as 192.168.1.50/24."
            )
            return problems
        network = ipaddress.ip_interface(net["address"]).network
        if network.prefixlen >= 31:
            problems.append("That prefix leaves no usable addresses. Use /30 or wider.")
        if not net.get("gateway"):
            problems.append(
                "A static address needs a gateway or the box cannot reach the internet."
            )
        elif ipaddress.ip_address(net["gateway"]) not in network:
            problems.append(
                f"The gateway {net['gateway']} is outside {network}. "
                "Check the address and the prefix."
            )
        if not net.get("nameservers"):
            problems.append("Add at least one DNS server or name lookups will stop working.")
    return problems


# ---------------------------------------------------------------- apply


def stage(net: dict[str, Any], hostname: str | None = None) -> Path:
    """Write the request the privileged helper will read back."""
    cfgmod.ensure_panel_dir()
    path = request_path()
    payload = {"network": net, "hostname": hostname}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    os.chmod(path, 0o660)
    return path


def apply_request() -> tuple[bool, str]:
    """Ask the privileged helper to apply the staged request."""
    if cfgmod.dev_mode():
        return True, "dev mode, network settings saved but not applied"
    helper = helper_path()
    if not helper.exists():
        return False, "the network helper is not installed"
    result = _run(["sudo", "-n", str(helper)], timeout=APPLY_TIMEOUT)
    if result.returncode == 0:
        return True, (result.stdout or "network settings applied").strip()[-400:]
    detail = (result.stderr or result.stdout or "netplan failed").strip()
    return False, detail[-400:]


def _roll_back(previous: str | None, reapply: bool = False) -> None:
    """Put back whatever the console had written before this attempt.

    None means the console had written nothing, so the right previous state is
    no file at all and the settings the Ubuntu image shipped with.
    """
    try:
        if previous is None:
            MANAGED_FILE.unlink(missing_ok=True)
        else:
            MANAGED_FILE.write_text(previous, encoding="utf-8")
            os.chmod(MANAGED_FILE, 0o600)
    except OSError as exc:
        print(f"could not restore the previous network file: {exc}", file=sys.stderr)
        return

    _run(["netplan", "generate"])
    if reapply:
        _run(["netplan", "apply"], timeout=APPLY_TIMEOUT)
    print("the previous network settings are back in place", file=sys.stderr)


def apply_staged() -> int:
    """Root side. Validate the staged request again and write netplan."""
    path = request_path()
    try:
        payload = cfgmod.read_staged(path)
    except (OSError, ValueError) as exc:
        print(f"no usable network request at {path}: {exc}", file=sys.stderr)
        return 2

    net, warnings = cfgmod.validate_network(payload.get("network"))
    for warning in warnings:
        print(f"network: {warning}", file=sys.stderr)

    problems = preflight(net)
    if problems:
        for problem in problems:
            print(f"network: {problem}", file=sys.stderr)
        return 3

    hostname = payload.get("hostname")
    if isinstance(hostname, str) and hostname.strip():
        candidate = hostname.strip().lower()
        if cfgmod.HOSTNAME_RE.match(candidate):
            result = _run(["hostnamectl", "set-hostname", candidate])
            if result.returncode == 0:
                print(f"hostname set to {candidate}")
            else:
                print(f"could not set the hostname: {result.stderr.strip()}", file=sys.stderr)
        else:
            print(f"hostname {hostname!r} is not usable, left alone", file=sys.stderr)

    previous: str | None = None
    if MANAGED_FILE.exists():
        try:
            previous = MANAGED_FILE.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"could not read the current network file: {exc}", file=sys.stderr)

    if not net["managed"]:
        if MANAGED_FILE.exists():
            MANAGED_FILE.unlink()
            print(f"removed {MANAGED_FILE}, the image defaults are back in charge")
        else:
            print("nothing to remove, the image defaults are already in charge")
    else:
        try:
            rendered = render_netplan(net)
        except ValueError as exc:
            print(f"network: {exc}", file=sys.stderr)
            return 4
        NETPLAN_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MANAGED_FILE.with_suffix(".tmp")
        tmp.write_text(rendered, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, MANAGED_FILE)
        print(f"wrote {MANAGED_FILE}")

    generate = _run(["netplan", "generate"])
    if generate.returncode != 0:
        print(f"netplan rejected the file: {generate.stderr.strip()}", file=sys.stderr)
        _roll_back(previous)
        return 5

    apply_result = _run(["netplan", "apply"], timeout=APPLY_TIMEOUT)
    if apply_result.returncode != 0:
        # The box may be half configured at this point, so put the previous
        # settings back and activate them rather than leaving it stranded.
        print(f"netplan apply failed: {apply_result.stderr.strip()}", file=sys.stderr)
        _roll_back(previous, reapply=True)
        return 6

    print("network settings applied")
    return 0


def clear() -> tuple[bool, str]:
    """Hand the interface back to whatever the image configured."""
    stage({**cfgmod.NETWORK_DEFAULTS, "managed": False})
    return apply_request()


def main(argv: list[str] | None = None) -> int:
    cfgmod.init_logging()
    parser = argparse.ArgumentParser(prog="app.network", description="network helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="print the current network state as JSON")
    sub.add_parser("apply-staged", help="apply the staged request, run as root")
    render = sub.add_parser("render", help="print the netplan file for the saved settings")
    render.add_argument("--stdout", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(status(), indent=2))
        return 0
    if args.command == "apply-staged":
        return apply_staged()
    if args.command == "render":
        net = cfgmod.load()["network"]
        if not net["managed"]:
            print("# the console is not managing this interface")
            return 0
        print(render_netplan(net))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
