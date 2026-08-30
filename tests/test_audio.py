"""Audio discovery against captured output from real boxes."""

from __future__ import annotations

from app import audio


def test_parse_aplay_reads_every_pcm():
    text = (
        "**** List of PLAYBACK Hardware Devices ****\n"
        "card 0: PCH [HDA Intel PCH], device 0: ALC3232 Analog [ALC3232 Analog]\n"
        "  Subdevices: 1/1\n"
        "card 2: Device [USB Audio Device], device 0: USB Audio [USB Audio]\n"
    )
    devices = audio.parse_aplay(text)
    assert [(d.card_index, d.device_index) for d in devices] == [(0, 0), (2, 0)]
    assert devices[0].card_id == "PCH"
    assert devices[0].card_name == "HDA Intel PCH"
    assert devices[0].device_name == "ALC3232 Analog"
    assert devices[1].alsa == "hw:2,0"


def test_parse_aplay_ignores_noise():
    assert audio.parse_aplay("aplay: device_list:279: no soundcards found...\n") == []


def test_parse_cards_reads_driver_and_long_name():
    text = (
        " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
        "                      HDA Intel PCH at 0xf7d10000 irq 30\n"
        " 1 [Device         ]: USB-Audio - USB Audio Device\n"
        "                      C-Media at usb-0000:00:14.0-2, full speed\n"
    )
    cards = audio.parse_cards(text)
    assert cards[0]["driver"] == "HDA-Intel"
    assert cards[1]["name"] == "USB Audio Device"
    assert "usb-0000" in cards[1]["long_name"]


def test_classify_prefers_the_name_over_the_card_number():
    hdmi = audio.Device(0, "PCH", "HDA Intel PCH", 3, "HDMI 0")
    analog = audio.Device(0, "PCH", "HDA Intel PCH", 0, "ALC3232 Analog")
    assert audio.classify(hdmi, set()) == "hdmi"
    assert audio.classify(analog, set()) == "analog"


def test_classify_uses_sysfs_for_usb():
    device = audio.Device(1, "Device", "Generic Interface", 0, "Line Out")
    assert audio.classify(device, {1}) == "usb"
    assert audio.classify(device, set()) == "analog"


def test_classify_reads_displayport_as_hdmi():
    device = audio.Device(0, "GPU", "AMD GPU", 3, "DisplayPort 1")
    assert audio.classify(device, set()) == "hdmi"


def test_eld_parsing():
    text = "monitor_present\t1\neld_valid\t1\nmonitor_name\tSAMSUNG TV\n"
    values = audio.parse_eld(text)
    assert values["monitor_name"] == "SAMSUNG TV"
    assert audio.eld_is_attached(values) is True
    assert audio.eld_is_attached({"monitor_present": "1", "eld_valid": "0"}) is False
    assert audio.eld_is_attached({}) is False


# ---------------------------------------------------------------- whole boxes


def test_intel_box_picks_the_connected_hdmi_output(use_fixture):
    use_fixture("intel_hdmi_analog")
    scan = audio.discover()
    kinds = {d.alsa: d.kind for d in scan.devices}
    assert kinds == {"hw:0,0": "analog", "hw:0,3": "hdmi", "hw:0,7": "hdmi", "hw:0,8": "hdmi"}
    chosen = audio.select(scan, ["hdmi", "usb", "analog"])
    assert chosen is not None
    assert chosen.alsa == "hw:0,7"
    assert chosen.monitor == "SAMSUNG TV"


def test_intel_box_marks_the_dead_pcm_unavailable(use_fixture):
    use_fixture("intel_hdmi_analog")
    scan = audio.discover()
    dead = next(d for d in scan.devices if d.alsa == "hw:0,8")
    assert dead.available is False
    assert "No such device" in dead.note


def test_intel_box_honours_an_analog_first_priority(use_fixture):
    use_fixture("intel_hdmi_analog")
    scan = audio.discover()
    chosen = audio.select(scan, ["analog", "hdmi", "usb"])
    assert chosen is not None and chosen.alsa == "hw:0,0"


def test_hdmi_only_box(use_fixture):
    use_fixture("hdmi_only")
    scan = audio.discover()
    assert all(d.kind == "hdmi" for d in scan.devices)
    chosen = audio.select(scan, ["hdmi", "usb", "analog"])
    assert chosen is not None and chosen.alsa == "hw:0,3"
    assert chosen.connected is True


def test_hdmi_only_box_still_picks_hdmi_when_analog_is_first(use_fixture):
    use_fixture("hdmi_only")
    scan = audio.discover()
    chosen = audio.select(scan, ["analog", "usb", "hdmi"])
    assert chosen is not None and chosen.kind == "hdmi"


def test_usb_box_sees_the_interface(use_fixture):
    use_fixture("usb_interface")
    scan = audio.discover()
    usb = next(d for d in scan.devices if d.alsa == "hw:1,0")
    assert usb.kind == "usb"
    assert usb.available is True


def test_usb_box_selects_the_interface_when_usb_leads(use_fixture):
    use_fixture("usb_interface")
    scan = audio.discover()
    chosen = audio.select(scan, ["usb", "hdmi", "analog"])
    assert chosen is not None and chosen.alsa == "hw:1,0"


def test_usb_box_skips_the_hdmi_that_will_not_open(use_fixture):
    use_fixture("usb_interface")
    scan = audio.discover()
    chosen = audio.select(scan, ["hdmi", "usb", "analog"])
    assert chosen is not None
    assert chosen.alsa != "hw:0,3"


def test_box_with_no_working_audio(use_fixture):
    use_fixture("no_audio")
    scan = audio.discover()
    assert scan.devices == []
    assert scan.errors
    assert audio.select(scan, ["hdmi", "usb", "analog"]) is None


def test_resolve_reports_no_device_when_there_is_none(use_fixture):
    use_fixture("no_audio")
    result = audio.resolve({**_config(), "audio_mode": "auto"})
    assert result["device"] is None
    assert "no usable playback device" in result["reason"]


def test_resolve_honours_a_manual_choice(use_fixture):
    use_fixture("intel_hdmi_analog")
    result = audio.resolve({**_config(), "audio_mode": "manual", "audio_device": "hw:0,0"})
    assert result["device"] == "hw:0,0"
    assert result["reason"] == "manual selection"


def test_resolve_does_not_second_guess_a_manual_choice(use_fixture):
    use_fixture("intel_hdmi_analog")
    result = audio.resolve({**_config(), "audio_mode": "manual", "audio_device": "hw:0,8"})
    assert result["device"] == "hw:0,8"
    assert "did not open" in result["reason"]


def test_resolve_flags_a_manual_device_that_vanished(use_fixture):
    use_fixture("usb_interface")
    result = audio.resolve({**_config(), "audio_mode": "manual", "audio_device": "hw:9,9"})
    assert result["device"] == "hw:9,9"
    assert "not in the current device list" in result["reason"]


def test_apply_writes_runtime_state(use_fixture):
    use_fixture("hdmi_only")
    result = audio.apply(_config())
    assert result["device"] == "hw:0,3"
    state = audio.read_state()
    assert state["device"] == "hw:0,3"
    assert audio.current_device() == "hw:0,3"


def test_ranking_puts_a_connected_display_first():
    connected = audio.Device(0, "PCH", "PCH", 7, "HDMI 1", kind="hdmi", connected=True)
    unknown = audio.Device(0, "PCH", "PCH", 3, "HDMI 0", kind="hdmi", connected=None)
    dark = audio.Device(0, "PCH", "PCH", 8, "HDMI 2", kind="hdmi", connected=False)
    order = sorted([dark, unknown, connected], key=lambda d: audio.rank_key(d, ["hdmi"]))
    assert [d.device_index for d in order] == [7, 3, 8]


def test_ranking_breaks_ties_on_the_lowest_index():
    first = audio.Device(0, "PCH", "PCH", 0, "Analog", kind="analog")
    second = audio.Device(1, "PCH", "PCH", 0, "Analog", kind="analog")
    order = sorted([second, first], key=lambda d: audio.rank_key(d, ["analog"]))
    assert [d.card_index for d in order] == [0, 1]


def test_a_busy_device_that_the_player_holds_still_counts_as_available(monkeypatch):
    monkeypatch.setattr(
        audio, "_probe_result", lambda device: (False, "audio open error: Device or resource busy")
    )
    device = audio.Device(0, "PCH", "PCH", 3, "HDMI 0", kind="hdmi")
    audio.probe(device, in_use="hw:0,3")
    assert device.available is True
    assert device.note == "in use by the player"


def test_a_busy_device_nobody_claims_is_unavailable(monkeypatch):
    monkeypatch.setattr(
        audio, "_probe_result", lambda device: (False, "audio open error: Device or resource busy")
    )
    device = audio.Device(0, "PCH", "PCH", 3, "HDMI 0", kind="hdmi")
    audio.probe(device, in_use=None)
    assert device.available is False


# ---------------------------------------------------------------- mixer


def test_scontents_parsing_finds_capabilities():
    text = (
        "Simple mixer control 'Master',0\n"
        "  Capabilities: pvolume pswitch pswitch-joined\n"
        "  Playback channels: Front Left - Front Right\n"
        "Simple mixer control 'IEC958',0\n"
        "  Capabilities: pswitch pswitch-joined\n"
        "Simple mixer control 'Capture',0\n"
        "  Capabilities: cvolume cswitch\n"
    )
    controls = audio.parse_scontents(text)
    assert [name for name, _, _ in controls] == ["Master", "IEC958", "Capture"]
    playback = audio.playback_controls(controls)
    assert [name for name, _, _ in playback] == ["Master", "IEC958"]


def test_playback_controls_keeps_controls_with_no_capability_line():
    controls = [("PCM", 0, set())]
    assert audio.playback_controls(controls) == controls


def test_playback_controls_drops_a_capture_only_control_with_no_capabilities():
    controls = [("Mic Capture", 0, set())]
    assert audio.playback_controls(controls) == []


def _config():
    from app import config

    return dict(config.DEFAULTS)


def test_the_probe_retries_through_plughw_before_giving_up(monkeypatch):
    """A raw hw: device that only speaks S32_LE refuses the fixed probe formats
    even though mpv opens it, so a working USB interface used to be reported as
    broken."""
    import subprocess

    tried: list[str] = []

    def fake_run(cmd, timeout=0):
        tried.append(cmd[2])
        ok = cmd[2].startswith("plughw")
        return subprocess.CompletedProcess(
            cmd, 0 if ok else 1, "", "" if ok else "Sample format non available"
        )

    monkeypatch.delenv("VLAUNCH_AUDIO_FIXTURE", raising=False)
    monkeypatch.setenv("VLAUNCH_DEV", "0")
    monkeypatch.setattr(audio, "_run", fake_run)
    ok, note = audio._probe_result("hw:1,0")
    assert ok is True
    assert tried[0] == "hw:1,0"
    assert any(t.startswith("plughw") for t in tried)


def test_a_busy_device_short_circuits_without_trying_plughw(monkeypatch):
    import subprocess

    tried: list[str] = []

    def fake_run(cmd, timeout=0):
        tried.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 1, "", "audio open error: Device or resource busy")

    monkeypatch.delenv("VLAUNCH_AUDIO_FIXTURE", raising=False)
    monkeypatch.setenv("VLAUNCH_DEV", "0")
    monkeypatch.setattr(audio, "_run", fake_run)
    ok, note = audio._probe_result("hw:0,3")
    assert ok is False
    assert "busy" in note.lower()
    assert tried == ["hw:0,3"]


def test_the_test_tone_explains_itself_when_the_player_holds_the_output(monkeypatch):
    import subprocess

    monkeypatch.setenv("VLAUNCH_DEV", "0")
    monkeypatch.setattr(
        audio,
        "_run",
        lambda cmd, timeout=0: subprocess.CompletedProcess(
            cmd, 1, "", "Playback open error: -16,Device or resource busy"
        ),
    )
    ok, message = audio.test_tone("hw:0,3")
    assert ok is False
    assert "stop playback" in message
    assert "-16" not in message
