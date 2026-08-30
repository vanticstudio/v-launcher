"""Every page and endpoint answers under VLAUNCH_DEV=1."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from app import config, media  # noqa: E402
from app import web as webmod  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    webmod._scan_cache["data"] = None
    webmod._scan_cache["at"] = 0.0
    monkeypatch.setattr(media, "_boost_job", {"state": "idle"}, raising=False)
    with TestClient(webmod.app) as test_client:
        yield test_client


def _fake_media(name: str = "clip.mp4", body: bytes = b"x" * 32):
    path = config.media_dir() / name
    path.write_bytes(body)
    return path


def test_index_renders_the_brand_name(client):
    config.save({**config.DEFAULTS, "brand_name": "Stand Three"})
    response = client.get("/")
    assert response.status_code == 200
    assert "Stand Three" in response.text
    assert "http://" not in response.text.replace("http://www.w3.org", "")


def test_index_pulls_no_external_assets(client):
    text = client.get("/").text
    for marker in ("cdn.", "googleapis", "unpkg", "jsdelivr", "//fonts"):
        assert marker not in text


def test_static_files_are_served(client):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/favicon.svg").status_code == 200


def test_healthz(client):
    assert client.get("/healthz").text == "ok"


def test_status_shape(client):
    data = client.get("/api/status").json()
    assert {"config", "player", "unit", "audio", "boost"}.issubset(data)
    assert data["player"]["connected"] is False


def test_system_reports_the_basics(client):
    data = client.get("/api/system").json()
    assert data["hostname"]
    assert "free" in data["disk"]
    assert data["dev_mode"] is True


def test_logs_endpoint_answers(client):
    response = client.get("/api/logs")
    assert response.status_code == 200
    assert response.text


def test_media_listing_starts_empty(client):
    data = client.get("/api/media").json()
    assert data["files"] == []
    assert data["disk"]["free"] > 0


def test_media_listing_shows_a_file(client, monkeypatch):
    monkeypatch.setattr(media, "ffprobe", lambda path: {"format": {}, "streams": []})
    _fake_media()
    names = [item["name"] for item in client.get("/api/media").json()["files"]]
    assert names == ["clip.mp4"]


def test_upload_rejects_the_wrong_extension(client):
    response = client.put("/api/media/upload?filename=payload.sh", content=b"x")
    assert response.status_code == 400
    assert "unsupported" in response.json()["message"]


def test_upload_rejects_an_empty_body(client):
    response = client.put("/api/media/upload?filename=clip.mp4", content=b"")
    assert response.status_code == 400


def test_upload_rejects_a_file_with_no_video_stream(client, monkeypatch):
    monkeypatch.setattr(media, "ffprobe", lambda path: {"format": {}, "streams": []})
    response = client.put("/api/media/upload?filename=clip.mp4", content=b"x" * 4096)
    assert response.status_code == 400
    assert "video stream" in response.json()["message"]
    assert list(config.media_dir().glob("*.part")) == []


def test_upload_stores_a_valid_file(client, monkeypatch):
    monkeypatch.setattr(media, "validate_video", lambda path: (True, ""))
    response = client.put("/api/media/upload?filename=Big Clip.mp4", content=b"y" * 8192)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["name"] == "Big Clip.mp4"
    assert (config.media_dir() / "Big Clip.mp4").read_bytes() == b"y" * 8192


def test_upload_leaves_no_partial_file_behind(client, monkeypatch):
    monkeypatch.setattr(media, "validate_video", lambda path: (True, ""))
    client.put("/api/media/upload?filename=clip.mp4", content=b"y" * 1024)
    assert list(config.media_dir().glob(".upload-*.part")) == []


def test_form_upload_path(client, monkeypatch):
    monkeypatch.setattr(media, "validate_video", lambda path: (True, ""))
    response = client.post(
        "/api/media/upload",
        files={"file": ("form.mp4", b"z" * 2048, "video/mp4")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert (config.media_dir() / "form.mp4").exists()


def test_form_upload_rejects_the_wrong_extension(client):
    response = client.post("/api/media/upload", files={"file": ("bad.txt", b"z", "text/plain")})
    assert response.status_code == 400


def test_activate_sets_the_config(client):
    _fake_media()
    response = client.post("/api/media/clip.mp4/activate")
    assert response.status_code == 200
    assert config.load()["active_media"] == "clip.mp4"


def test_activate_refuses_a_missing_file(client):
    assert client.post("/api/media/ghost.mp4/activate").status_code == 404


def test_activate_refuses_a_path(client):
    assert client.post("/api/media/..%2Fconfig.json/activate").status_code in (400, 404)


def test_delete_clears_the_active_file(client):
    _fake_media()
    client.post("/api/media/clip.mp4/activate")
    response = client.request("DELETE", "/api/media/clip.mp4")
    assert response.status_code == 200
    assert config.load()["active_media"] is None


def test_delete_reports_a_missing_file(client):
    assert client.request("DELETE", "/api/media/ghost.mp4").status_code == 404


def test_boost_refuses_a_missing_file(client):
    assert client.post("/api/media/ghost.mp4/boost").status_code == 400


def test_boost_state_rides_on_the_status_endpoint(client):
    assert "state" in client.get("/api/status").json()["boost"]


def test_audio_devices_lists_the_fixture_box(client):
    data = client.get("/api/audio/devices").json()
    devices = data["scan"]["devices"]
    assert [d["alsa"] for d in devices] == ["hw:0,0", "hw:0,3", "hw:0,7", "hw:0,8"]
    assert data["mode"] == "auto"


def test_audio_rescan_answers(client):
    assert client.post("/api/audio/rescan").json()["scan"]["devices"]


def test_audio_select_manual_then_auto(client):
    response = client.post("/api/audio/select", json={"mode": "manual", "device": "hw:0,0"})
    assert response.status_code == 200
    cfg = config.load()
    assert cfg["audio_mode"] == "manual" and cfg["audio_device"] == "hw:0,0"

    client.post("/api/audio/select", json={"mode": "auto"})
    assert config.load()["audio_mode"] == "auto"


def test_audio_select_rejects_rubbish(client):
    assert client.post("/api/audio/select", json={"mode": "sideways"}).status_code == 400
    assert client.post(
        "/api/audio/select", json={"mode": "manual", "device": "hw:0,0; reboot"}
    ).status_code == 400


def test_volume_is_saved_and_clamped(client):
    assert client.post("/api/audio/volume", json={"volume": 250}).json()["volume"] == 100
    assert config.load()["volume"] == 100
    client.post("/api/audio/volume", json={"volume": 30})
    assert config.load()["volume"] == 30


def test_volume_rejects_a_string(client):
    assert client.post("/api/audio/volume", json={"volume": "loud"}).status_code == 400


def test_mute_endpoint(client):
    assert client.post("/api/audio/mute", json={"mute": True}).json()["mute"] is True


def test_test_tone_endpoint(client):
    response = client.post("/api/audio/test", json={"device": "hw:0,0"})
    assert response.status_code == 200


def test_test_tone_needs_a_device(client):
    assert client.post("/api/audio/test", json={}).status_code == 400


def test_config_get_and_set(client):
    assert client.get("/api/config").json()["brand_name"] == "Vantic Professional Services"
    response = client.post("/api/config", json={"brand_name": "Foyer", "loop_mode": "once"})
    assert response.status_code == 200
    cfg = config.load()
    assert cfg["brand_name"] == "Foyer" and cfg["loop_mode"] == "once"


def test_config_ignores_keys_it_does_not_own(client):
    assert client.post("/api/config", json={"web_port": 22}).status_code == 400
    assert config.load()["web_port"] == 7777


def test_system_actions_answer(client):
    for path in ("restart-player", "reboot", "shutdown"):
        assert client.post(f"/api/system/{path}").status_code == 200


def test_token_locks_the_panel_and_the_api(client):
    config.save({**config.DEFAULTS, "auth_token": "letmein"})
    assert client.get("/api/status").status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/login").status_code == 200


def test_login_with_the_right_token_opens_the_panel(client):
    config.save({**config.DEFAULTS, "auth_token": "letmein"})
    bad = client.post("/login", data={"token": "nope"}, follow_redirects=False)
    assert bad.headers["location"] == "/login?bad=1"
    good = client.post("/login", data={"token": "letmein"}, follow_redirects=False)
    assert good.status_code == 303
    assert client.get("/api/status").status_code == 200
    client.get("/logout")
    assert client.get("/api/status").status_code == 401


def test_a_cross_site_post_is_refused_even_with_no_token(client):
    """A page on another site can post a form at this box without being able to
    read the answer, which is enough to shut it down."""
    response = client.post(
        "/api/system/shutdown",
        headers={"origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert "another site" in response.json()["message"]


def test_a_same_origin_post_still_works(client):
    response = client.post(
        "/api/system/restart-player",
        headers={"origin": "http://testserver"},
    )
    assert response.status_code == 200


def test_a_script_on_the_lan_with_no_browser_headers_still_works(client):
    assert client.post("/api/system/restart-player").status_code == 200


def test_a_fetch_labelled_cross_site_is_refused(client):
    response = client.post(
        "/api/network/dhcp",
        headers={"sec-fetch-site": "cross-site"},
    )
    assert response.status_code == 403


def test_a_static_address_with_no_prefix_is_refused_not_quietly_downgraded(client):
    response = client.post(
        "/api/network",
        json={"interface": "eno1", "method": "static", "address": "192.168.1.50"},
    )
    assert response.status_code == 400
    assert "prefix" in response.json()["message"]
    assert config.load()["network"]["managed"] is False


def test_export_leaves_out_identity_addressing_and_the_port(client):
    config.save({**config.DEFAULTS, "auth_token": "secret", "web_port": 8123})
    body = client.get("/api/config/export", headers={"cookie": "vlaunch_token=secret"}).json()
    assert "auth_token" not in body
    assert "network" not in body
    assert "web_port" not in body
    assert body["brand_name"] == "Vantic Professional Services"
