"""Network discovery, netplan rendering and the checks that run before applying."""

from __future__ import annotations

import ipaddress

import pytest

from app import config, network


@pytest.fixture
def dhcp_box(monkeypatch):
    from tests.conftest import FIXTURES

    monkeypatch.setenv("VLAUNCH_NETWORK_FIXTURE", str(FIXTURES / "net_dhcp"))


@pytest.fixture
def static_box(monkeypatch):
    from tests.conftest import FIXTURES

    monkeypatch.setenv("VLAUNCH_NETWORK_FIXTURE", str(FIXTURES / "net_static"))


def test_interfaces_skips_loopback_and_virtual_bridges(dhcp_box):
    names = [i.name for i in network.interfaces()]
    assert "lo" not in names
    assert "docker0" not in names
    assert set(names) == {"enp1s0", "enp2s0"}


def test_the_live_interface_sorts_first(dhcp_box):
    found = network.interfaces()
    assert found[0].name == "enp1s0"
    assert found[0].carrier is True
    assert found[1].carrier is False


def test_interface_carries_its_address_and_gateway(dhcp_box):
    live = next(i for i in network.interfaces() if i.name == "enp1s0")
    assert live.addresses == ["192.168.1.42/24"]
    assert live.gateway == "192.168.1.1"
    assert live.mac == "9c:6b:00:11:22:33"


def test_nameservers_are_read_from_resolv_conf(dhcp_box):
    assert network.nameservers_in_use() == ["127.0.0.53", "192.168.1.1"]


def test_status_reports_everything_the_view_needs(dhcp_box):
    data = network.status()
    assert data["hostname"]
    assert len(data["interfaces"]) == 2
    assert data["config"]["method"] == "dhcp"
    assert data["web_port"] == 7777


# ---------------------------------------------------------------- netplan


def _static(**overrides):
    base = {
        "managed": True,
        "interface": "enp1s0",
        "method": "static",
        "address": "192.168.1.50/24",
        "gateway": "192.168.1.1",
        "nameservers": ["1.1.1.1"],
    }
    base.update(overrides)
    return base


def test_dhcp_netplan_is_minimal():
    text = network.render_netplan({**_static(), "method": "dhcp"})
    assert "dhcp4: true" in text
    assert "addresses:" not in text
    assert text.startswith("# Managed by the Vantic video launcher console.")


def test_static_netplan_uses_a_default_route_not_the_retired_gateway4():
    text = network.render_netplan(_static())
    assert "gateway4" not in text
    assert "routes:" in text
    assert "- to: default" in text
    assert "via: 192.168.1.1" in text
    assert "- 192.168.1.50/24" in text


def test_static_netplan_lists_every_nameserver():
    text = network.render_netplan(_static(nameservers=["1.1.1.1", "9.9.9.9"]))
    assert "- 1.1.1.1" in text
    assert "- 9.9.9.9" in text


def test_netplan_refuses_a_junk_interface_name():
    with pytest.raises(ValueError):
        network.render_netplan(_static(interface="enp1s0; rm -rf /"))


def test_netplan_output_parses_as_the_shape_netplan_expects():
    text = network.render_netplan(_static())
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines[0] == "network:"
    assert lines[1] == "  version: 2"
    assert lines[2] == "  ethernets:"
    assert lines[3] == "    enp1s0:"
    for line in lines:
        assert "\t" not in line


# ---------------------------------------------------------------- preflight


def test_preflight_passes_a_sound_static_setup():
    assert network.preflight(_static(), available=["enp1s0"]) == []


def test_preflight_catches_a_gateway_on_another_subnet():
    problems = network.preflight(_static(gateway="10.0.0.1"), available=["enp1s0"])
    assert any("outside" in p for p in problems)


def test_preflight_wants_a_gateway():
    problems = network.preflight(_static(gateway=None), available=["enp1s0"])
    assert any("gateway" in p for p in problems)


def test_preflight_wants_dns():
    problems = network.preflight(_static(nameservers=[]), available=["enp1s0"])
    assert any("DNS" in p for p in problems)


def test_preflight_rejects_an_interface_that_is_not_there():
    problems = network.preflight(_static(), available=["eno1"])
    assert any("no interface called" in p for p in problems)


def test_preflight_rejects_a_prefix_with_no_usable_addresses():
    problems = network.preflight(_static(address="192.168.1.50/31", gateway="192.168.1.50"),
                                 available=["enp1s0"])
    assert any("no usable addresses" in p for p in problems)


def test_preflight_is_quiet_about_dhcp():
    assert network.preflight({"interface": "enp1s0", "method": "dhcp"}, available=["enp1s0"]) == []


# ---------------------------------------------------------------- validation


def test_config_keeps_a_valid_static_block():
    net, warnings = config.validate_network(_static())
    assert net["method"] == "static"
    assert net["address"] == "192.168.1.50/24"
    assert warnings == []


def test_config_rejects_an_address_with_no_prefix():
    net, warnings = config.validate_network(_static(address="192.168.1.50"))
    assert net["method"] == "dhcp"
    assert any("prefix" in w for w in warnings)


def test_config_rejects_an_ipv6_address():
    net, _ = config.validate_network(_static(address="2001:db8::1/64"))
    assert net["method"] == "dhcp"


def test_config_accepts_nameservers_as_a_typed_string():
    net, _ = config.validate_network(_static(nameservers="1.1.1.1, 8.8.8.8 9.9.9.9"))
    assert net["nameservers"] == ["1.1.1.1", "8.8.8.8", "9.9.9.9"]


def test_config_drops_a_nameserver_that_is_not_an_address():
    net, warnings = config.validate_network(_static(nameservers=["1.1.1.1", "not-a-server"]))
    assert net["nameservers"] == ["1.1.1.1"]
    assert any("nameserver" in w for w in warnings)


def test_config_caps_the_nameserver_list():
    servers = ["1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4", "5.5.5.5"]
    net, _ = config.validate_network(_static(nameservers=servers))
    assert len(net["nameservers"]) == 4


def test_config_clears_static_details_when_switching_back_to_dhcp():
    net, _ = config.validate_network({**_static(), "method": "dhcp"})
    assert net["address"] is None
    assert net["gateway"] is None


def test_config_rejects_a_shell_injection_in_the_interface_name():
    net, warnings = config.validate_network(_static(interface="eth0 && reboot"))
    assert net["interface"] is None
    assert any("usable name" in w for w in warnings)


def test_hostname_rules():
    assert config.HOSTNAME_RE.match("lobby-screen")
    assert config.HOSTNAME_RE.match("box1")
    assert not config.HOSTNAME_RE.match("Lobby Screen")
    assert not config.HOSTNAME_RE.match("-leading")
    assert not config.HOSTNAME_RE.match("has_underscore")


def test_gateway_inside_the_network_is_what_preflight_checks():
    network_obj = ipaddress.ip_interface("192.168.1.50/24").network
    assert ipaddress.ip_address("192.168.1.1") in network_obj
    assert ipaddress.ip_address("10.0.0.1") not in network_obj


def test_wireless_interfaces_are_shown_but_never_configured():
    """A netplan ethernets block is wrong for a wireless adapter, and Wi Fi
    setup is out of scope for this appliance."""
    assert network.is_wired("enp1s0") is True
    assert network.is_wired("eno1") is True
    assert network.is_wired("eth0") is True
    assert network.is_wired("wlp3s0") is False
    assert network.is_wired("wlan0") is False

    problems = network.preflight(
        {"interface": "wlp3s0", "method": "dhcp"}, available=["wlp3s0"]
    )
    assert any("wireless" in p for p in problems)
