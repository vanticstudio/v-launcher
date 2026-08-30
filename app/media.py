"""Media storage: upload handling, ffprobe validation, listing and loudness boost."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import config as cfgmod

log = logging.getLogger("vlaunch.media")

ALLOWED_EXTENSIONS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v")
THUMB_DIRNAME = ".thumbs"
THUMB_WIDTH = 480
CHUNK_SIZE = 1024 * 1024
HEADROOM_BYTES = 1024 * 1024 * 1024  # keep a gigabyte free after every upload
MAX_NAME_LENGTH = 120
UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._ -]")

_cache_lock = threading.Lock()
_boost_lock = threading.Lock()
_boost_job: dict[str, Any] = {"state": "idle"}


# ---------------------------------------------------------------- names


def sanitize_name(raw: str) -> str | None:
    """Make a safe bare filename. Returns None when the extension is not allowed."""
    if not raw:
        return None
    candidate = os.path.basename(raw.replace("\\", "/")).strip()
    if not candidate:
        return None
    stem, dot, ext = candidate.rpartition(".")
    if not dot:
        return None
    ext = "." + UNSAFE_CHARS.sub("", ext).lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None
    stem = UNSAFE_CHARS.sub("_", stem).strip(" .")
    stem = re.sub(r"_{2,}", "_", stem)
    if not stem.strip("_ ."):
        stem = "video"
    stem = stem[: MAX_NAME_LENGTH - len(ext)]
    return f"{stem}{ext}"


def unique_name(name: str, directory: Path | None = None) -> str:
    """Add a numeric suffix rather than overwriting an existing file."""
    directory = directory or cfgmod.media_dir()
    if not (directory / name).exists():
        return name
    stem, dot, ext = name.rpartition(".")
    counter = 2
    while True:
        candidate = f"{stem}-{counter}{dot}{ext}"
        if not (directory / candidate).exists():
            return candidate
        counter += 1


def resolve(name: str) -> Path | None:
    """Map a stored media name to a path inside the media directory, or None."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    directory = cfgmod.media_dir()
    path = directory / name
    try:
        resolved = path.resolve()
        base = directory.resolve()
    except OSError:
        return None
    if resolved.parent != base or not resolved.is_file():
        return None
    return resolved


# ---------------------------------------------------------------- probing


def ffprobe(path: Path) -> dict[str, Any]:
    """Container and stream summary. Empty dict when ffprobe cannot read it."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        log.error("ffprobe is not installed")
        return {}
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("ffprobe failed on %s: %s", path.name, exc)
        return {}
    if result.returncode != 0:
        log.warning("ffprobe rejected %s: %s", path.name, (result.stderr or "").strip()[-300:])
        return {}
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        log.warning("ffprobe output for %s was not JSON: %s", path.name, exc)
        return {}


def summarise(probe: dict[str, Any]) -> dict[str, Any]:
    """Pull the few fields the panel shows out of a full ffprobe dump."""
    info: dict[str, Any] = {
        "duration": None,
        "width": None,
        "height": None,
        "video_codec": None,
        "audio_codec": None,
        "has_video": False,
    }
    if not probe:
        return info
    try:
        info["duration"] = float(probe.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        info["duration"] = None
    for stream in probe.get("streams", []):
        kind = stream.get("codec_type")
        if kind == "video" and not info["has_video"]:
            # Cover art is a video stream with no real dimensions, so require both.
            if stream.get("width") and stream.get("height"):
                info["has_video"] = True
                info["width"] = stream.get("width")
                info["height"] = stream.get("height")
                info["video_codec"] = stream.get("codec_name")
        elif kind == "audio" and info["audio_codec"] is None:
            info["audio_codec"] = stream.get("codec_name")
    return info


def validate_video(path: Path) -> tuple[bool, str]:
    info = summarise(ffprobe(path))
    if not info["has_video"]:
        return False, "the file has no playable video stream"
    return True, ""


# ---------------------------------------------------------------- cache


def _cache_path() -> Path:
    return cfgmod.panel_dir() / "media-cache.json"


def _load_cache() -> dict[str, Any]:
    try:
        return json.loads(_cache_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict[str, Any]) -> None:
    cfgmod.ensure_panel_dir()
    path = _cache_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("could not write the media cache: %s", exc)


def _cache_key(stat: os.stat_result) -> str:
    return f"{stat.st_size}:{int(stat.st_mtime)}"


def listing() -> list[dict[str, Any]]:
    """Every stored media file with size, duration and resolution."""
    directory = cfgmod.media_dir()
    try:
        entries = sorted(p for p in directory.iterdir() if p.is_file())
    except OSError as exc:
        log.warning("could not list %s: %s", directory, exc)
        return []

    with _cache_lock:
        cache = _load_cache()
        changed = False
        items: list[dict[str, Any]] = []
        for path in entries:
            if path.suffix.lower() not in ALLOWED_EXTENSIONS:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            key = _cache_key(stat)
            cached = cache.get(path.name)
            if not cached or cached.get("key") != key:
                info = summarise(ffprobe(path))
                cache[path.name] = {"key": key, "info": info}
                changed = True
            else:
                info = cached["info"]
            items.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "modified": int(stat.st_mtime),
                    "thumb": thumb_path(path.name).exists(),
                    **info,
                }
            )
        for name in list(cache):
            if not (directory / name).exists():
                cache.pop(name, None)
                changed = True
        if changed:
            _save_cache(cache)
    return items


def delete(name: str) -> tuple[bool, str]:
    path = resolve(name)
    if path is None:
        return False, "file not found"
    try:
        path.unlink()
    except OSError as exc:
        return False, f"could not delete: {exc}"
    thumb_path(name).unlink(missing_ok=True)
    return True, "deleted"


def delete_many(names: list[str]) -> tuple[list[str], list[str]]:
    """Delete a selection. Returns what went and what did not."""
    removed: list[str] = []
    failed: list[str] = []
    for name in names:
        ok, _ = delete(name)
        (removed if ok else failed).append(name)
    return removed, failed


def rename(name: str, new_name: str) -> tuple[bool, str, str]:
    """Rename a stored file, keeping it inside the media directory."""
    path = resolve(name)
    if path is None:
        return False, "", "file not found"
    safe = sanitize_name(new_name)
    if safe is None:
        return False, "", "that name is not allowed, keep the file extension"
    if safe == name:
        return True, name, "nothing to change"
    final = unique_name(safe)
    try:
        os.replace(path, cfgmod.media_dir() / final)
    except OSError as exc:
        return False, "", f"could not rename: {exc}"
    thumb_path(name).unlink(missing_ok=True)
    return True, final, "renamed"


# ---------------------------------------------------------------- thumbnails


def thumb_dir() -> Path:
    return cfgmod.media_dir() / THUMB_DIRNAME


def thumb_path(name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return thumb_dir() / f"{safe}.jpg"


def ensure_thumbnail(name: str) -> Path | None:
    """One frame from a few seconds in, cached beside the library.

    A poster frame is the difference between a list of filenames and a library
    someone can actually recognise a clip in.
    """
    source = resolve(name)
    if source is None:
        return None
    target = thumb_path(name)
    try:
        if target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
            return target
    except OSError:
        pass

    thumb_dir().mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp.jpg")
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                "3",
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-vf",
                f"scale={THUMB_WIDTH}:-2",
                "-q:v",
                "4",
                "-y",
                str(tmp),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        log.warning("ffmpeg is not installed, no thumbnails")
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("thumbnail for %s failed: %s", name, exc)
        tmp.unlink(missing_ok=True)
        return None

    if result.returncode != 0 or not tmp.exists():
        # A clip shorter than the seek point needs the first frame instead.
        tmp.unlink(missing_ok=True)
        retry = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", str(source), "-frames:v", "1",
                "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "4", "-y", str(tmp),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if retry.returncode != 0 or not tmp.exists():
            log.info("no thumbnail for %s: %s", name, (retry.stderr or "").strip()[-200:])
            tmp.unlink(missing_ok=True)
            return None

    try:
        os.replace(tmp, target)
        os.chmod(target, 0o644)
    except OSError as exc:
        log.warning("could not store the thumbnail for %s: %s", name, exc)
        tmp.unlink(missing_ok=True)
        return None
    return target


def prune_thumbnails() -> None:
    """Drop poster frames whose clip has gone."""
    directory = thumb_dir()
    if not directory.exists():
        return
    try:
        wanted = {
            thumb_path(item.name).name
            for item in cfgmod.media_dir().iterdir()
            if item.is_file() and item.suffix.lower() in ALLOWED_EXTENSIONS
        }
    except OSError:
        return
    for path in directory.glob("*.jpg"):
        if path.name in wanted:
            continue
        try:
            path.unlink()
        except OSError:
            continue


# ---------------------------------------------------------------- disk


def disk_free() -> dict[str, int]:
    directory = cfgmod.media_dir()
    directory.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(directory)
    return {"total": usage.total, "used": usage.used, "free": usage.free}


def space_check(size: int | None) -> tuple[bool, str]:
    """Refuse an upload that would not leave a gigabyte spare."""
    free = disk_free()["free"]
    if size is None:
        if free <= HEADROOM_BYTES:
            return False, "not enough free disk space"
        return True, ""
    if size + HEADROOM_BYTES > free:
        return (
            False,
            f"file needs {human_size(size)} but only {human_size(free)} is free, "
            "and a gigabyte is kept spare",
        )
    return True, ""


def human_size(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


# ---------------------------------------------------------------- uploads


def new_temp_path() -> Path:
    """Reserve a temp file in the media directory.

    It lives beside the finished files so the final move is a rename rather than
    a copy of several gigabytes, and mkstemp reserves the name so two uploads
    landing at once cannot collide.
    """
    directory = cfgmod.media_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=str(directory), prefix=".upload-", suffix=".part")
    os.close(handle)
    return Path(name)


def finalise(temp_path: Path, requested_name: str) -> tuple[bool, str, str]:
    """Validate the finished upload and move it into place.

    Returns success, final name and a message.
    """
    safe = sanitize_name(requested_name)
    if safe is None:
        temp_path.unlink(missing_ok=True)
        allowed = " ".join(ALLOWED_EXTENSIONS)
        return False, "", f"unsupported file type, allowed extensions are {allowed}"

    ok, message = validate_video(temp_path)
    if not ok:
        temp_path.unlink(missing_ok=True)
        return False, "", message

    final_name = unique_name(safe)
    target = cfgmod.media_dir() / final_name
    try:
        os.replace(temp_path, target)
        os.chmod(target, 0o644)
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        return False, "", f"could not store the file: {exc}"
    return True, final_name, "stored"


def cleanup_partials(max_age_seconds: int = 6 * 3600) -> None:
    """Drop abandoned .part files from interrupted uploads."""
    directory = cfgmod.media_dir()
    now = time.time()
    try:
        candidates = list(directory.glob(".upload-*.part"))
    except OSError:
        return
    for path in candidates:
        try:
            if now - path.stat().st_mtime > max_age_seconds:
                path.unlink()
                log.info("removed stale partial upload %s", path.name)
        except OSError:
            continue


# ---------------------------------------------------------------- loudness boost


def boost_status() -> dict[str, Any]:
    with _boost_lock:
        return dict(_boost_job)


def _set_boost(**changes: Any) -> None:
    with _boost_lock:
        _boost_job.update(changes)


def _audio_codec_for(extension: str) -> list[str]:
    if extension == ".webm":
        return ["-c:a", "libopus", "-b:a", "160k"]
    return ["-c:a", "aac", "-b:a", "256k"]


def _boost_seconds(duration: float | None) -> float:
    """Wall clock bound for one boost. A copy plus an audio encode is fast."""
    return max(900.0, (duration or 0.0) * 20 + 600.0)


def _claim_boost() -> bool:
    """Take the boost slot atomically.

    Checking the state and then setting it are two operations, and two taps on a
    phone are two threadpool threads, which was enough to start two ffmpeg
    processes writing into the same output file.
    """
    with _boost_lock:
        if _boost_job.get("state") == "running":
            return False
        _boost_job.clear()
        _boost_job.update(state="running", percent=0, message="preparing", output=None)
        return True


def _release_boost() -> None:
    """Hand the slot back for a request that never started a job."""
    with _boost_lock:
        _boost_job.clear()
        _boost_job.update(state="idle")


def _boost_worker(source: Path, target: Path, duration: float | None) -> None:
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
        "-af",
        "loudnorm=I=-14:TP=-1.5:LRA=11",
        *_audio_codec_for(target.suffix.lower()),
        str(target),
    ]
    log.info("boosting %s into %s", source.name, target.name)
    try:
        # Both streams on one pipe. Two pipes with only one of them being read
        # deadlocks the moment ffmpeg fills the other, which a file with damaged
        # audio packets does in about a thousand error lines.
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except (OSError, ValueError) as exc:
        _set_boost(state="error", message=f"could not start ffmpeg: {exc}")
        return

    # A timer, not a check inside the read loop: a wedged ffmpeg produces no
    # output at all, so the loop would never come back round to notice.
    timed_out = threading.Event()

    def _give_up() -> None:
        timed_out.set()
        process.kill()

    watchdog = threading.Timer(_boost_seconds(duration), _give_up)
    watchdog.daemon = True
    watchdog.start()

    recent: deque[str] = deque(maxlen=40)
    try:
        for line in process.stdout or ():
            stripped = line.strip()
            if stripped.startswith("out_time_us=") and duration:
                raw = stripped.split("=", 1)[1]
                try:
                    seconds = int(raw) / 1_000_000
                except ValueError:
                    continue
                percent = max(0, min(99, int(seconds / duration * 100)))
                _set_boost(percent=percent)
            elif stripped and "=" not in stripped.split(" ", 1)[0]:
                recent.append(stripped)
        code = process.wait(timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        process.kill()
        target.unlink(missing_ok=True)
        _set_boost(state="error", message=f"ffmpeg failed: {exc}")
        return
    finally:
        watchdog.cancel()
        if process.stdout:
            process.stdout.close()

    if timed_out.is_set():
        target.unlink(missing_ok=True)
        _set_boost(state="error", message="ffmpeg took too long and was stopped")
        return
    if code != 0:
        target.unlink(missing_ok=True)
        detail = " ".join(recent) or "ffmpeg failed"
        _set_boost(state="error", message=detail.strip()[-300:])
        return
    _set_boost(state="done", percent=100, message=f"created {target.name}", output=target.name)


def start_boost(name: str) -> tuple[bool, str]:
    """Produce a louder copy of a file. The original is never touched."""
    if not _claim_boost():
        return False, "a boost is already running"

    started = False
    try:
        source = resolve(name)
        if source is None:
            return False, "file not found"

        info = summarise(ffprobe(source))
        if info["audio_codec"] is None:
            return False, "that file has no audio stream to boost"

        ok, message = space_check(source.stat().st_size)
        if not ok:
            return False, message

        stem, _, ext = source.name.rpartition(".")
        target_name = unique_name(f"{stem}.boosted.{ext}")
        target = cfgmod.media_dir() / target_name

        _set_boost(
            percent=0,
            message=f"boosting {source.name}",
            source=source.name,
            output=target_name,
        )
        thread = threading.Thread(
            target=_boost_worker,
            args=(source, target, info["duration"]),
            daemon=True,
            name="vlaunch-boost",
        )
        thread.start()
        started = True
        return True, f"boosting {source.name} into {target_name}"
    except OSError as exc:
        return False, f"could not start the boost: {exc}"
    finally:
        # Every path that leaves without a running thread is a rejected request,
        # not a failed job, so the slot goes back to idle rather than sticking
        # at error and blocking the next attempt.
        if not started:
            _release_boost()
