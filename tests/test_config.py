"""Config load, validation, atomic save and recovery from a corrupt file."""

from __future__ import annotations

import json
import os

from app import config


def test_defaults_match_the_packaged_file():
    packaged = json.loads(config.default_config_path().read_text(encoding="utf-8"))
    assert packaged == config.DEFAULTS


def test_load_without_a_file_returns_defaults():
    assert config.load() == config.DEFAULTS


def test_save_then_load_round_trip():
    config.save({**config.DEFAULTS, "brand_name": "Front Desk", "volume": 80})
    loaded = config.load()
    assert loaded["brand_name"] == "Front Desk"
    assert loaded["volume"] == 80


def test_save_is_atomic_and_leaves_no_temp_files():
    config.save(config.DEFAULTS)
    leftovers = [p for p in config.root().iterdir() if p.name.startswith(".config.")]
    assert leftovers == []


def test_saved_file_is_valid_json_with_every_key():
    config.save(config.DEFAULTS)
    written = json.loads(config.config_path().read_text(encoding="utf-8"))
    assert set(written) == set(config.DEFAULTS)


def test_corrupt_file_falls_back_to_defaults_and_is_preserved():
    config.config_path().write_text("{ this is not json", encoding="utf-8")
    loaded = config.load()
    assert loaded == config.DEFAULTS
    kept = [p for p in config.root().iterdir() if ".corrupt-" in p.name]
    assert len(kept) == 1
    assert "not json" in kept[0].read_text(encoding="utf-8")


def test_truncated_file_recovers():
    config.save(config.DEFAULTS)
    path = config.config_path()
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: len(text) // 2], encoding="utf-8")
    assert config.load() == config.DEFAULTS


def test_empty_file_recovers():
    config.config_path().write_text("", encoding="utf-8")
    assert config.load() == config.DEFAULTS


def test_a_json_list_is_not_a_config():
    config.config_path().write_text("[1, 2, 3]", encoding="utf-8")
    assert config.load() == config.DEFAULTS


def test_volume_is_clamped():
    assert config.validate({"volume": 500})[0]["volume"] == 100
    assert config.validate({"volume": -20})[0]["volume"] == 0
    assert config.validate({"volume": "not a number"})[0]["volume"] == 100


def test_unknown_audio_mode_falls_back_to_auto():
    cleaned, warnings = config.validate({"audio_mode": "telepathy"})
    assert cleaned["audio_mode"] == "auto"
    assert any("audio_mode" in w for w in warnings)


def test_manual_mode_without_a_device_falls_back_to_auto():
    cleaned, _ = config.validate({"audio_mode": "manual", "audio_device": None})
    assert cleaned["audio_mode"] == "auto"


def test_active_media_rejects_a_path():
    cleaned, warnings = config.validate({"active_media": "../../etc/passwd"})
    assert cleaned["active_media"] is None
    assert any("active_media" in w for w in warnings)


def test_active_media_rejects_a_hidden_file():
    assert config.validate({"active_media": ".ssh"})[0]["active_media"] is None


def test_active_media_keeps_a_plain_name():
    assert config.validate({"active_media": "loop.mp4"})[0]["active_media"] == "loop.mp4"


def test_audio_device_rejects_shell_characters():
    cleaned, _ = config.validate({"audio_device": "hw:0,0; rm -rf /"})
    assert cleaned["audio_device"] is None


def test_audio_device_accepts_a_normal_name():
    cleaned, _ = config.validate({"audio_device": "hw:1,0"})
    assert cleaned["audio_device"] == "hw:1,0"


def test_audio_priority_is_completed_and_deduplicated():
    cleaned, _ = config.validate({"audio_priority": ["usb", "usb", "nonsense"]})
    assert cleaned["audio_priority"] == ["usb", "hdmi", "analog"]


def test_unknown_keys_are_dropped():
    cleaned, warnings = config.validate({"surprise": True})
    assert "surprise" not in cleaned
    assert any("surprise" in w for w in warnings)


def test_brand_name_falls_back_when_blank():
    assert config.validate({"brand_name": "   "})[0]["brand_name"] == "SET_ME"


def test_install_default_never_clobbers():
    config.save({**config.DEFAULTS, "brand_name": "Kept"})
    assert config.install_default_if_missing() is False
    assert config.load()["brand_name"] == "Kept"


def test_install_default_creates_the_file_once():
    assert config.install_default_if_missing() is True
    assert config.config_path().exists()


def test_update_merges_and_persists():
    config.save(config.DEFAULTS)
    config.update(volume=42, loop_mode="once")
    loaded = config.load()
    assert loaded["volume"] == 42
    assert loaded["loop_mode"] == "once"


def test_save_survives_a_stale_temp_leftover():
    config.save(config.DEFAULTS)
    stale = config.root() / ".config.stale.tmp"
    stale.write_text("junk", encoding="utf-8")
    config.save({**config.DEFAULTS, "volume": 10})
    assert config.load()["volume"] == 10
    os.unlink(stale)


def test_a_corrupt_config_is_quarantined_once_not_on_every_read():
    """The panel polls every two seconds. Copying the broken file aside rather
    than moving it filled the directory and the journal for as long as anyone
    had the console open."""
    config.config_path().write_text("{ broken", encoding="utf-8")
    for _ in range(5):
        assert config.load() == config.DEFAULTS
    kept = [p for p in config.root().iterdir() if ".corrupt-" in p.name]
    assert len(kept) == 1
    assert not config.config_path().exists()


def test_a_static_address_needs_an_explicit_prefix():
    net, warnings = config.validate_network(
        {"managed": True, "interface": "eno1", "method": "static", "address": "192.168.1.50"}
    )
    assert net["method"] == "dhcp"
    assert any("prefix" in w for w in warnings)


def test_the_console_port_stays_above_the_privileged_range():
    assert config.validate({"web_port": 80})[0]["web_port"] == config.MIN_PORT
    assert config.validate({"web_port": 99999})[0]["web_port"] == config.MAX_PORT
    assert config.validate({"web_port": 8080})[0]["web_port"] == 8080


def test_loop_count_is_clamped_to_something_sane():
    assert config.validate({"loop_count": 0})[0]["loop_count"] == 1
    assert config.validate({"loop_count": 50000})[0]["loop_count"] == 9999
