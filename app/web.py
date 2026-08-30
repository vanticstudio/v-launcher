"""FastAPI panel for uploading media, choosing audio output and driving the box.

Everything it serves is vendored in this repo. The box may never see the
internet again after install day.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio.to_thread
from fastapi import BackgroundTasks, FastAPI, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.requests import ClientDisconnect

from . import __version__
from . import audio as audiomod
from . import config as cfgmod
from . import media as mediamod
from . import network as networkmod
from . import player as playermod
from . import storage as storagemod

log = logging.getLogger("vlaunch.web")

COOKIE_NAME = "vlaunch_token"
HERE = Path(__file__).resolve().parent
OPEN_PATHS = ("/login", "/static", "/favicon.ico", "/healthz")

templates = Jinja2Templates(directory=str(HERE / "templates"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    cfgmod.init_logging()
    cfgmod.ensure_run_dir()
    cfgmod.media_dir().mkdir(parents=True, exist_ok=True)
    cfgmod.install_default_if_missing()
    mediamod.cleanup_partials()
    log.info("web panel %s starting, root %s", __version__, cfgmod.root())
    yield


app = FastAPI(
    title="Video Launcher",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

_scan_cache: dict[str, Any] = {"at": 0.0, "data": None}


# ---------------------------------------------------------------- helpers


def _ip_addresses() -> list[str]:
    """Every non loopback IPv4 address on the box."""
    addresses: list[str] = []
    try:
        result = subprocess.run(
            ["ip", "-o", "-4", "addr", "show", "scope", "global"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                address = parts[3].split("/")[0]
                if address and not address.startswith("127."):
                    addresses.append(address)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("ip addr failed: %s", exc)

    if not addresses:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.settimeout(0.2)
            probe.connect(("192.0.2.1", 9))
            addresses.append(probe.getsockname()[0])
            probe.close()
        except OSError:
            pass
    return sorted(set(addresses))


def _uptime_seconds() -> int:
    try:
        with open("/proc/uptime", encoding="utf-8") as handle:
            return int(float(handle.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return 0


def system_info() -> dict[str, Any]:
    cfg = cfgmod.load()
    disk = mediamod.disk_free()
    return {
        "hostname": socket.gethostname(),
        "addresses": _ip_addresses(),
        "port": cfg["web_port"],
        "version": __version__,
        "uptime": _uptime_seconds(),
        "disk": disk,
        "disk_human": {
            "free": mediamod.human_size(disk["free"]),
            "total": mediamod.human_size(disk["total"]),
        },
        "dev_mode": cfgmod.dev_mode(),
        "player": playermod.unit_state(playermod.PLAYER_UNIT),
        "web": playermod.unit_state(playermod.WEB_UNIT),
    }


def _scan(force: bool = False, max_age: float = 60.0) -> dict[str, Any]:
    """Device scan with a short cache, because probing costs a second per device."""
    now = time.monotonic()
    if not force and _scan_cache["data"] and now - _scan_cache["at"] < max_age:
        return _scan_cache["data"]
    data = audiomod.discover(do_probe=True, in_use=audiomod.current_device()).to_dict()
    _scan_cache["at"] = now
    _scan_cache["data"] = data
    return data


def _ok(message: str = "", **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": True, "message": message, **extra})


def _fail(message: str, status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "message": message, **extra}, status_code=status)


# ---------------------------------------------------------------- auth


@app.middleware("http")
async def upload_size_gate(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Refuse an oversized form upload before a byte of it is spooled.

    FastAPI reads the whole multipart body before any handler or dependency
    runs, so by the time the route could check, the disk is already full. The
    doubled allowance covers the spool file plus the copy into the library.
    """
    if request.method == "POST" and request.url.path == "/api/media/upload":
        raw_length = request.headers.get("content-length", "")
        if not raw_length.isdigit():
            return JSONResponse(
                {"ok": False, "message": "the upload did not declare its size"},
                status_code=411,
            )
        declared = int(raw_length)
        free = mediamod.disk_free()["free"]
        if declared * 2 + mediamod.HEADROOM_BYTES > free:
            return JSONResponse(
                {
                    "ok": False,
                    "message": (
                        f"that upload needs {mediamod.human_size(declared * 2)} of working "
                        f"space and only {mediamod.human_size(free)} is free"
                    ),
                },
                status_code=507,
            )
    return await call_next(request)


@app.middleware("http")
async def auth_gate(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    # A page on another site can post a form at this box without ever being able
    # to read the answer, which is enough to shut it down or knock it off its
    # address. Browsers label those requests and scripts on the LAN do not send
    # either header, so genuine tooling keeps working.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        same_origin = True
        if origin:
            expected = f"{request.url.scheme}://{request.url.netloc}"
            same_origin = origin == expected
        elif site:
            same_origin = site == "same-origin"
        if not same_origin:
            return JSONResponse(
                {"ok": False, "message": "that request came from another site"},
                status_code=403,
            )

    token = cfgmod.load()["auth_token"]
    path = request.url.path
    if token and not path.startswith(OPEN_PATHS):
        supplied = request.cookies.get(COOKIE_NAME, "")
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            if path.startswith("/api"):
                return JSONResponse({"ok": False, "message": "token required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, bad: int = 0) -> Any:
    cfg = cfgmod.load()
    return templates.TemplateResponse(
        request,
        "login.html",
        {"brand_name": cfg["brand_name"], "bad": bool(bad), "version": __version__},
    )


@app.post("/login")
def login_submit(token: str = Form("")) -> Any:
    cfg = cfgmod.load()
    expected = cfg["auth_token"]
    if not expected:
        return RedirectResponse("/", status_code=303)
    if not hmac.compare_digest(token.encode(), expected.encode()):
        return RedirectResponse("/login?bad=1", status_code=303)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        expected,
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        samesite="lax",
    )
    return response


@app.get("/logout")
def logout() -> Any:
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response


# ---------------------------------------------------------------- pages


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> Any:
    cfg = cfgmod.load()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "brand_name": cfg["brand_name"],
            "version": __version__,
            "config": cfg,
            "protected": bool(cfg["auth_token"]),
        },
    )


# ---------------------------------------------------------------- status


@app.get("/api/status")
def api_status() -> Any:
    cfg = cfgmod.load()
    state = audiomod.read_state()
    player = playermod.status()
    active = cfg["active_media"]
    active_exists = bool(active and mediamod.resolve(active))
    return {
        "config": cfg,
        "player": player,
        "unit": playermod.unit_state(),
        "audio": {
            "device": state.get("device"),
            "kind": state.get("kind"),
            "mode": state.get("mode"),
            "reason": state.get("reason", ""),
            "applied_at": state.get("applied_at"),
        },
        "active_media": active,
        "active_media_exists": active_exists,
        "playback": {
            "loop_mode": cfg["loop_mode"],
            "loop_count": cfg["loop_count"],
        },
        "boost": mediamod.boost_status(),
        "time": int(time.time()),
    }


@app.get("/api/system")
def api_system() -> Any:
    return system_info()


@app.get("/api/logs", response_class=PlainTextResponse)
def api_logs(unit: str = Query("player"), lines: int = Query(200, ge=1, le=2000)) -> str:
    target = playermod.WEB_UNIT if unit == "web" else playermod.PLAYER_UNIT
    return playermod.journal(target, lines)


# ---------------------------------------------------------------- media


@app.get("/api/media")
def api_media() -> Any:
    mediamod.cleanup_partials()
    return {"files": mediamod.listing(), "disk": mediamod.disk_free()}


@app.put("/api/media/upload")
async def api_upload_stream(request: Request, filename: str = Query(...)) -> Any:
    """Raw body upload. The browser sends the file as the request body."""
    if mediamod.sanitize_name(filename) is None:
        allowed = " ".join(mediamod.ALLOWED_EXTENSIONS)
        return _fail(f"unsupported file type, allowed extensions are {allowed}")

    declared: int | None = None
    raw_length = request.headers.get("content-length")
    if raw_length and raw_length.isdigit():
        declared = int(raw_length)

    ok, message = mediamod.space_check(declared)
    if not ok:
        return _fail(message, status=507)

    temp_path = mediamod.new_temp_path()
    limit = mediamod.disk_free()["free"] - mediamod.HEADROOM_BYTES
    written = 0
    keep = False
    try:
        handle = await anyio.to_thread.run_sync(lambda: open(temp_path, "wb"))
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if written > limit:
                    raise OSError("upload would fill the disk")
                await anyio.to_thread.run_sync(handle.write, chunk)
        finally:
            await anyio.to_thread.run_sync(handle.close)

        if written == 0:
            return _fail("the upload was empty")

        # finalise moves the temp file into place when it is happy with it, and
        # removes it when it is not, so from here on it owns the file.
        keep = True
        ok, name, message = await anyio.to_thread.run_sync(
            mediamod.finalise, temp_path, filename
        )
        if not ok:
            return _fail(message)
        return _ok(f"stored {name}", name=name, size=written)
    except ClientDisconnect:
        # Someone closed the tab or lost Wi Fi halfway through a big file.
        log.info("upload of %s was cancelled after %s bytes", filename, written)
        return _fail("upload cancelled", status=499)
    except OSError as exc:
        return _fail(f"upload failed: {exc}", status=507)
    finally:
        if not keep:
            temp_path.unlink(missing_ok=True)


@app.post("/api/media/upload")
async def api_upload_form(file: UploadFile = File(...)) -> Any:
    """Plain form upload, used when the browser cannot run the streaming path."""
    if mediamod.sanitize_name(file.filename or "") is None:
        allowed = " ".join(mediamod.ALLOWED_EXTENSIONS)
        return _fail(f"unsupported file type, allowed extensions are {allowed}")

    ok, message = mediamod.space_check(None)
    if not ok:
        return _fail(message, status=507)

    temp_path = mediamod.new_temp_path()

    def _drain() -> int:
        total = 0
        with open(temp_path, "wb") as handle:
            while True:
                chunk = file.file.read(mediamod.CHUNK_SIZE)
                if not chunk:
                    break
                handle.write(chunk)
                total += len(chunk)
        return total

    try:
        written = await anyio.to_thread.run_sync(_drain)
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        return _fail(f"upload failed: {exc}", status=507)

    if written == 0:
        temp_path.unlink(missing_ok=True)
        return _fail("the upload was empty")

    ok, name, message = await anyio.to_thread.run_sync(
        mediamod.finalise, temp_path, file.filename or ""
    )
    if not ok:
        return _fail(message)
    return RedirectResponse("/", status_code=303)


@app.post("/api/media/{name}/activate")
def api_activate(name: str) -> Any:
    path = mediamod.resolve(name)
    if path is None:
        return _fail("file not found", status=404)
    cfgmod.update(active_media=path.name)
    ok, message = playermod.restart()
    return _ok(f"playing {path.name}" if ok else message, restarted=ok)


@app.delete("/api/media/{name}")
def api_delete(name: str) -> Any:
    cfg = cfgmod.load()
    ok, message = mediamod.delete(name)
    if not ok:
        return _fail(message, status=404)
    if cfg["active_media"] == name:
        cfgmod.update(active_media=None)
        playermod.restart()
        return _ok("deleted the active file, the player is showing the info screen")
    return _ok(message)


@app.get("/api/media/{name}/thumb")
def api_thumb(name: str) -> Any:
    path = await_thumb(name)
    if path is None:
        return _fail("no poster frame for that file", status=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=60"},
    )


def await_thumb(name: str) -> Path | None:
    if mediamod.resolve(name) is None:
        return None
    return mediamod.ensure_thumbnail(name)


@app.post("/api/media/{name}/rename")
def api_rename(name: str, payload: dict[str, Any]) -> Any:
    cfg = cfgmod.load()
    ok, final, message = mediamod.rename(name, str(payload.get("name", "")))
    if not ok:
        return _fail(message, status=404 if message == "file not found" else 400)
    if cfg["active_media"] == name:
        cfgmod.update(active_media=final)
    return _ok(f"renamed to {final}", name=final)


@app.post("/api/media/delete")
def api_delete_many(payload: dict[str, Any]) -> Any:
    names = payload.get("names")
    if not isinstance(names, list) or not names:
        return _fail("select at least one file")
    cfg = cfgmod.load()
    removed, failed = mediamod.delete_many([str(n) for n in names][:200])
    if cfg["active_media"] in removed:
        cfgmod.update(active_media=None)
        playermod.restart()
    if not removed:
        return _fail("nothing was deleted")
    message = f"deleted {len(removed)} file{'s' if len(removed) != 1 else ''}"
    if failed:
        message += f", {len(failed)} could not be removed"
    return _ok(message, removed=removed, failed=failed)


@app.post("/api/media/{name}/boost")
def api_boost(name: str) -> Any:
    ok, message = mediamod.start_boost(name)
    return _ok(message) if ok else _fail(message)


@app.get("/api/frame.jpg")
def api_frame() -> Any:
    """The frame the display is showing right now."""
    path = playermod.screenshot()
    if path is None:
        return _fail("the player is not running", status=503)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------- audio


@app.get("/api/audio/devices")
def api_audio_devices() -> Any:
    cfg = cfgmod.load()
    return {
        "scan": _scan(),
        "mode": cfg["audio_mode"],
        "configured": cfg["audio_device"],
        "priority": cfg["audio_priority"],
        "state": audiomod.read_state(),
    }


@app.post("/api/audio/rescan")
def api_audio_rescan() -> Any:
    cfg = cfgmod.load()
    return {
        "scan": _scan(force=True),
        "mode": cfg["audio_mode"],
        "configured": cfg["audio_device"],
        "state": audiomod.read_state(),
    }


@app.post("/api/audio/select")
def api_audio_select(payload: dict[str, Any]) -> Any:
    mode = payload.get("mode", "auto")
    device = payload.get("device")
    if mode not in cfgmod.AUDIO_MODES:
        return _fail("mode must be auto or manual")
    if mode == "manual":
        if not isinstance(device, str) or not cfgmod.ALSA_DEVICE_RE.match(device):
            return _fail("pick a device from the list")
        cfgmod.update(audio_mode="manual", audio_device=device)
    else:
        cfgmod.update(audio_mode="auto")
    _scan_cache["data"] = None
    ok, message = playermod.restart()
    return _ok("audio output saved" if ok else message, restarted=ok)


@app.post("/api/audio/volume")
def api_audio_volume(payload: dict[str, Any]) -> Any:
    try:
        volume = int(payload.get("volume", 100))
    except (TypeError, ValueError):
        return _fail("volume must be a number")
    volume = max(0, min(100, volume))
    cfgmod.update(volume=volume)
    live = playermod.set_property("volume", volume)
    return _ok(f"volume {volume}", volume=volume, live=live)


@app.post("/api/audio/mute")
def api_audio_mute(payload: dict[str, Any]) -> Any:
    muted = bool(payload.get("mute", False))
    playermod.set_property("mute", muted)
    return _ok("muted" if muted else "unmuted", mute=muted)


@app.post("/api/audio/test")
def api_audio_test(payload: dict[str, Any]) -> Any:
    device = payload.get("device") or audiomod.current_device()
    if not device:
        return _fail("no audio device to test")
    interrupt = bool(payload.get("interrupt", False))
    ok, message = audiomod.test_tone(device, interrupt=interrupt)
    if ok:
        return _ok(message, device=device)
    return _fail(message, device=device, busy="stop playback" in message)


# ---------------------------------------------------------------- playback


@app.post("/api/playback")
def api_playback(payload: dict[str, Any]) -> Any:
    changes: dict[str, Any] = {}
    if "loop_mode" in payload:
        if payload["loop_mode"] not in cfgmod.LOOP_MODES:
            return _fail("loop mode must be forever, count or once")
        changes["loop_mode"] = payload["loop_mode"]
    if "loop_count" in payload:
        try:
            count = int(payload["loop_count"])
        except (TypeError, ValueError):
            return _fail("the repeat count must be a whole number")
        if not 1 <= count <= 9999:
            return _fail("the repeat count must be between 1 and 9999")
        changes["loop_count"] = count
    for key in ("mute_on_boot", "show_info_screen_when_idle"):
        if key in payload:
            changes[key] = bool(payload[key])
    if "hwdec" in payload:
        if payload["hwdec"] not in cfgmod.HWDEC_VALUES:
            return _fail("that decoder setting is not one of the supported values")
        changes["hwdec"] = payload["hwdec"]
    if not changes:
        return _fail("nothing to change")

    cfg = cfgmod.update(**changes)
    restarted = False
    if payload.get("apply", True):
        restarted, _ = playermod.restart()
    return _ok(
        "playback settings applied" if restarted else "playback settings saved",
        config=cfg,
        restarted=restarted,
    )


# ---------------------------------------------------------------- storage


@app.get("/api/storage")
def api_storage() -> Any:
    return {
        "usage": storagemod.usage(),
        "devices": storagemod.devices(),
        "files": mediamod.listing(),
    }


@app.post("/api/storage/action")
def api_storage_action(payload: dict[str, Any]) -> Any:
    action = payload.get("action")
    if action not in ("use-external", "use-internal", "format"):
        return _fail("that storage action is not supported")

    if action == "use-internal":
        storagemod.stage("use-internal")
        ok, message = storagemod.run_helper()
        return _ok(message) if ok else _fail(message, status=500)

    device = str(payload.get("device", ""))
    if payload.get("confirm") != device:
        return _fail("type the device path to confirm")
    allowed, reason = storagemod.guard(device, destructive=True)
    if not allowed:
        return _fail(reason)

    storagemod.stage(
        action,
        device=device,
        confirm=device,
        label=str(payload.get("label", "VLAUNCH"))[:16],
    )
    ok, message = storagemod.run_helper()
    return _ok(message) if ok else _fail(message, status=500)


# ---------------------------------------------------------------- network


@app.get("/api/network")
def api_network() -> Any:
    return networkmod.status()


@app.post("/api/network")
def api_network_set(payload: dict[str, Any]) -> Any:
    # validate_network falls back to DHCP for anything it cannot use, which is
    # the right thing for a config file on disk and the wrong thing here: an
    # operator who typed an address wants to be told, not quietly put on DHCP.
    if payload.get("method") == "static":
        raw_address = str(payload.get("address") or "").strip()
        if "/" not in raw_address:
            return _fail(
                "a static address needs a prefix, such as 192.168.1.50/24"
            )
    net, warnings = cfgmod.validate_network(
        {
            "managed": True,
            "interface": payload.get("interface"),
            "method": payload.get("method", "dhcp"),
            "address": payload.get("address"),
            "gateway": payload.get("gateway"),
            "nameservers": payload.get("nameservers", []),
        }
    )
    if payload.get("method") == "static" and net["method"] != "static":
        return _fail(" ".join(warnings) or "those static settings are not usable")
    problems = networkmod.preflight(net)
    if problems:
        return _fail(" ".join(problems), problems=problems, warnings=warnings)

    hostname = payload.get("hostname")
    if hostname is not None:
        candidate = str(hostname).strip().lower()
        if candidate and not cfgmod.HOSTNAME_RE.match(candidate):
            return _fail(
                "a hostname uses letters, numbers and hyphens, and starts with one of those"
            )
        hostname = candidate or None

    cfgmod.update(network=net)
    networkmod.stage(net, hostname=hostname)
    ok, message = networkmod.apply_request()
    if not ok:
        return _fail(message, status=500)
    return _ok(message, config=net, warnings=warnings)


@app.post("/api/network/dhcp")
def api_network_dhcp() -> Any:
    cfgmod.update(network=dict(cfgmod.NETWORK_DEFAULTS))
    ok, message = networkmod.clear()
    return _ok(message) if ok else _fail(message, status=500)


@app.post("/api/network/port")
def api_network_port(payload: dict[str, Any], background: BackgroundTasks) -> Any:
    try:
        port = int(payload.get("port", 0))
    except (TypeError, ValueError):
        return _fail("the port must be a whole number")
    if not cfgmod.MIN_PORT <= port <= cfgmod.MAX_PORT:
        return _fail(f"choose a port between {cfgmod.MIN_PORT} and {cfgmod.MAX_PORT}")
    if port == cfgmod.load()["web_port"]:
        return _fail("the console is already on that port")
    cfgmod.update(web_port=port)
    # The restart kills this process, so it has to happen after the answer has
    # gone out or the browser never learns where to look next.
    background.add_task(playermod.restart_web)
    return _ok(f"the console is moving to port {port}", port=port)


# ---------------------------------------------------------------- config


@app.get("/api/config")
def api_config_get() -> Any:
    return cfgmod.load()


@app.post("/api/config")
def api_config_set(payload: dict[str, Any]) -> Any:
    allowed = {
        "brand_name",
        "loop_mode",
        "loop_count",
        "hwdec",
        "mute_on_boot",
        "show_info_screen_when_idle",
        "auth_token",
        "audio_priority",
        "volume",
    }
    changes = {key: value for key, value in payload.items() if key in allowed}
    if not changes:
        return _fail("nothing to change")
    if "auth_token" in changes and changes["auth_token"] == "":
        changes["auth_token"] = None
    cfg = cfgmod.update(**changes)
    restart_needed = bool({"loop_mode", "loop_count", "hwdec", "mute_on_boot"} & set(changes))
    return _ok(
        "saved, restart the player to apply" if restart_needed else "saved",
        config=cfg,
    )


@app.get("/api/config/export")
def api_config_export() -> Any:
    """Download the settings so the next box can be set up the same way.

    Identity, addressing and the port are left out, because two boxes seeded
    from one file must not end up fighting over an address. Import drops the
    same three keys, so the file and the behaviour agree.
    """
    cfg = cfgmod.load()
    for key in ("auth_token", "network", "web_port"):
        cfg.pop(key, None)
    body = json.dumps(cfg, indent=2) + "\n"
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="vlaunch-config.json"'},
    )


@app.post("/api/config/import")
async def api_config_import(request: Request) -> Any:
    raw = await request.body()
    if len(raw) > 64 * 1024:
        return _fail("that file is too large to be a settings file")
    try:
        incoming = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _fail("that file is not readable settings")
    if not isinstance(incoming, dict):
        return _fail("that file is not readable settings")

    current = cfgmod.load()
    # Importing settings must never move the box onto someone else's addressing
    # or lock the console out, so identity and access stay where they are.
    incoming.pop("network", None)
    incoming.pop("auth_token", None)
    incoming.pop("web_port", None)
    merged = {**current, **incoming}
    merged["network"] = current["network"]
    merged["auth_token"] = current["auth_token"]
    merged["web_port"] = current["web_port"]
    cfg = cfgmod.save(merged)
    return _ok("settings imported", config=cfg)


@app.post("/api/system/factory-reset")
def api_factory_reset(payload: dict[str, Any]) -> Any:
    if payload.get("confirm") != "RESET":
        return _fail("type RESET to confirm")
    current = cfgmod.load()
    fresh = dict(cfgmod.DEFAULTS)
    fresh["network"] = current["network"]
    fresh["web_port"] = current["web_port"]
    cfgmod.save(fresh)
    playermod.restart()
    return _ok("settings are back to defaults, the media library was left alone")


# ---------------------------------------------------------------- system


@app.post("/api/system/restart-player")
def api_restart_player() -> Any:
    ok, message = playermod.restart()
    return _ok(message) if ok else _fail(message, status=500)


@app.post("/api/system/reboot")
def api_reboot() -> Any:
    ok, message = playermod.reboot()
    return _ok(message) if ok else _fail(message, status=500)


@app.post("/api/system/shutdown")
def api_shutdown() -> Any:
    ok, message = playermod.shutdown()
    return _ok(message) if ok else _fail(message, status=500)


def run() -> None:
    """Entry point for the systemd unit and for a hand run in development."""
    import uvicorn

    cfgmod.init_logging()
    port = int(os.environ.get("VLAUNCH_PORT") or cfgmod.load()["web_port"])
    # Access logging is off because the panel polls status every two seconds and
    # would otherwise bury the journal.
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level="info",
        access_log=False,
        timeout_keep_alive=75,
    )


if __name__ == "__main__":
    run()
