"""Storage inventory and external drive management for the console.

Everything destructive is refused on anything that is not a removable drive, and
the system disk is never a candidate. Partition tables are deliberately not
editable from the console. See the privileges section in README.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import config as cfgmod
from . import media as mediamod

log = logging.getLogger("vlaunch.storage")

REQUEST_FILE = "storage-request.json"
MOUNT_UNIT = Path("/etc/systemd/system/opt-vlaunch-media.mount")
STAGING_MOUNT = Path("/mnt/vlaunch-target")
UNDERLAY_MOUNT = Path("/mnt/vlaunch-underlay")
COMMAND_TIMEOUT = 60
FORMAT_TIMEOUT = 600

LSBLK_FIELDS = "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,VENDOR,RM,RO,HOTPLUG,UUID,LABEL,TRAN"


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
    return cfgmod.root() / "bin" / "storage-helper.sh"


# ---------------------------------------------------------------- inventory


def _fixture(name: str) -> str | None:
    override = os.environ.get("VLAUNCH_STORAGE_FIXTURE")
    if not override:
        return None
    try:
        return (Path(override) / name).read_text(encoding="utf-8")
    except OSError:
        return None


def _lsblk() -> list[dict[str, Any]]:
    fixture = _fixture("lsblk.json")
    raw = fixture if fixture is not None else _run(["lsblk", "-J", "-b", "-o", LSBLK_FIELDS]).stdout
    try:
        return json.loads(raw or "{}").get("blockdevices", [])
    except (json.JSONDecodeError, AttributeError):
        log.warning("could not read the block device list")
        return []


def _flatten(nodes: list[dict[str, Any]], parent: dict[str, Any] | None = None):
    for node in nodes:
        yield node, parent
        for child, _ in _flatten(node.get("children", []) or [], node):
            yield child, node


def _mount_source(path: Path) -> str:
    """Which device backs a path right now."""
    result = _run(["findmnt", "-n", "-o", "SOURCE", "--target", str(path)])
    return result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""


def _root_source() -> str:
    return _mount_source(Path("/"))


def _truthy(value: Any) -> bool:
    return value in (True, 1, "1", "true", "True")


def devices() -> list[dict[str, Any]]:
    """Every partition the console might use, with a plain reason when it cannot."""
    root_source = _root_source()
    media_source = _mount_source(cfgmod.media_dir())
    found: list[dict[str, Any]] = []

    for node, parent in _flatten(_lsblk()):
        if node.get("type") not in ("part", "disk"):
            continue
        if node.get("type") == "disk" and node.get("children"):
            continue  # the partitions on it are listed instead
        path = node.get("path") or ""
        if not path:
            continue

        removable = _truthy(node.get("rm")) or _truthy(node.get("hotplug"))
        if parent is not None:
            removable = removable or _truthy(parent.get("rm")) or _truthy(parent.get("hotplug"))
        transport = (node.get("tran") or (parent or {}).get("tran") or "").lower()
        removable = removable or transport == "usb"

        holds_system = path == root_source or (node.get("mountpoint") or "") in (
            "/",
            "/boot",
            "/boot/efi",
        )
        reason = ""
        if holds_system:
            reason = "This is the system disk. The console never touches it."
        elif not removable:
            reason = "Only removable drives can be managed from here."

        model = " ".join(
            part for part in ((node.get("vendor") or "").strip(), (node.get("model") or "").strip())
            if part
        )
        if not model and parent is not None:
            model = " ".join(
                part
                for part in (
                    (parent.get("vendor") or "").strip(),
                    (parent.get("model") or "").strip(),
                )
                if part
            )

        found.append(
            {
                "path": path,
                "name": node.get("name", ""),
                "size": int(node.get("size") or 0),
                "fstype": node.get("fstype") or "",
                "label": node.get("label") or "",
                "uuid": node.get("uuid") or "",
                "mountpoint": node.get("mountpoint") or "",
                "model": model or "Unknown device",
                "transport": transport,
                "removable": removable,
                "read_only": _truthy(node.get("ro")),
                "holds_system": holds_system,
                "in_use_for_media": bool(media_source) and path == media_source,
                "usable": bool(removable and not holds_system and not _truthy(node.get("ro"))),
                "reason": reason,
            }
        )
    return found


def usage() -> dict[str, Any]:
    """Where the space has gone, from the media library's point of view."""
    directory = cfgmod.media_dir()
    directory.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(directory)

    media_bytes = 0
    thumb_bytes = 0
    other_bytes = 0
    count = 0
    for path in directory.rglob("*"):
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue
        if path.suffix.lower() in mediamod.ALLOWED_EXTENSIONS and path.parent == directory:
            media_bytes += size
            count += 1
        elif path.parent.name == mediamod.THUMB_DIRNAME:
            thumb_bytes += size
        else:
            other_bytes += size

    source = _mount_source(directory)
    return {
        "path": str(directory),
        "device": source,
        "external": bool(source) and source != _root_source(),
        "total": disk.total,
        "used": disk.used,
        "free": disk.free,
        "media_bytes": media_bytes,
        "thumb_bytes": thumb_bytes,
        "other_bytes": other_bytes,
        "file_count": count,
        "headroom": mediamod.HEADROOM_BYTES,
        "mount_unit_installed": MOUNT_UNIT.exists(),
    }


# ---------------------------------------------------------------- privileged


def stage(action: str, **payload: Any) -> Path:
    cfgmod.ensure_panel_dir()
    path = request_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"action": action, **payload}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    os.chmod(path, 0o660)
    return path


def run_helper() -> tuple[bool, str]:
    if cfgmod.dev_mode():
        return True, "dev mode, storage left alone"
    helper = helper_path()
    if not helper.exists():
        return False, "the storage helper is not installed"
    result = _run(["sudo", "-n", str(helper)], timeout=FORMAT_TIMEOUT)
    if result.returncode == 0:
        return True, (result.stdout or "done").strip()[-400:]
    return False, (result.stderr or result.stdout or "the helper failed").strip()[-400:]


def _find(path: str) -> dict[str, Any] | None:
    return next((d for d in devices() if d["path"] == path), None)


def guard(path: str, destructive: bool) -> tuple[bool, str]:
    """The single place that decides whether a device may be touched."""
    device = _find(path)
    if device is None:
        return False, "that device is not connected"
    if device["holds_system"]:
        return False, "that is the system disk and the console never touches it"
    if not device["removable"]:
        return False, "only removable drives can be managed from the console"
    if device["read_only"]:
        return False, "that drive is write protected"
    if destructive and device["in_use_for_media"]:
        return (
            False,
            "that drive holds the media library, switch back to internal storage first",
        )
    return True, ""


# ---------------------------------------------------------------- root side


def _print(message: str) -> None:
    print(message, flush=True)


def _mount_unit_text(uuid: str) -> str:
    return (
        "# Managed by the Vantic video launcher console.\n"
        "[Unit]\n"
        "Description=Video launcher media storage\n"
        "\n"
        "[Mount]\n"
        f"What=/dev/disk/by-uuid/{uuid}\n"
        "Where=/opt/vlaunch/media\n"
        "Options=defaults,nofail,noatime\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _copy_library(source: Path, target: Path) -> tuple[int, int]:
    copied = 0
    total = 0
    for item in sorted(source.iterdir()):
        if not item.is_file() or item.suffix.lower() not in mediamod.ALLOWED_EXTENSIONS:
            continue
        shutil.copy2(item, target / item.name)
        copied += 1
        total += item.stat().st_size
    return copied, total


def _use_external(uuid: str, device_path: str) -> int:
    """Move the library onto a removable drive and mount it at the media path."""
    STAGING_MOUNT.mkdir(parents=True, exist_ok=True)
    if _run(["mount", device_path, str(STAGING_MOUNT)]).returncode != 0:
        _print("could not mount the drive")
        return 3

    try:
        media = cfgmod.media_dir()
        copied, total = _copy_library(media, STAGING_MOUNT)
        _print(f"copied {copied} files, {total} bytes onto the drive")
        os.chown(STAGING_MOUNT, *_service_ids())
        os.chmod(STAGING_MOUNT, 0o775)
    except OSError as exc:
        # A drive with a filesystem Linux cannot write, or one that fills up
        # partway through, must not reach the operator as a traceback.
        _run(["umount", str(STAGING_MOUNT)])
        _print(f"could not copy the library onto that drive: {exc}")
        return 6
    finally:
        _run(["umount", str(STAGING_MOUNT)])

    MOUNT_UNIT.write_text(_mount_unit_text(uuid), encoding="utf-8")
    os.chmod(MOUNT_UNIT, 0o644)
    _run(["systemctl", "daemon-reload"])
    if _run(["systemctl", "enable", "--now", MOUNT_UNIT.name]).returncode != 0:
        MOUNT_UNIT.unlink(missing_ok=True)
        _run(["systemctl", "daemon-reload"])
        _print("the drive could not be mounted at the media path, nothing was changed")
        return 4

    _reclaim_shadowed_library()
    _print("the media library now lives on the external drive")
    return 0


def _service_ids() -> tuple[int, int]:
    import pwd

    try:
        entry = pwd.getpwnam("vlaunch")
        return entry.pw_uid, entry.pw_gid
    except KeyError:
        return 0, 0


def _reclaim_shadowed_library() -> None:
    """Delete the copies now hidden underneath the new mount.

    Binding the parent directory exposes what the mount is covering, which is the
    only way to reach those files and stop them wasting the internal disk.
    """
    UNDERLAY_MOUNT.mkdir(parents=True, exist_ok=True)
    if _run(["mount", "--bind", "/opt/vlaunch", str(UNDERLAY_MOUNT)]).returncode != 0:
        _print("could not reach the shadowed copies, they are still using internal space")
        return
    try:
        hidden = UNDERLAY_MOUNT / "media"
        removed = 0
        for item in hidden.iterdir() if hidden.exists() else []:
            if item.is_file() and item.suffix.lower() in mediamod.ALLOWED_EXTENSIONS:
                item.unlink()
                removed += 1
        _print(f"reclaimed {removed} files from the internal disk")
    except OSError as exc:
        _print(f"could not reclaim the shadowed copies: {exc}")
    finally:
        _run(["umount", str(UNDERLAY_MOUNT)])


def _use_internal() -> int:
    if not MOUNT_UNIT.exists():
        _print("the media library is already on internal storage")
        return 0
    media = cfgmod.media_dir()
    external = _mount_source(media)
    STAGING_MOUNT.mkdir(parents=True, exist_ok=True)
    UNDERLAY_MOUNT.mkdir(parents=True, exist_ok=True)

    # Copy back through a bind of the parent so the internal directory is
    # writable while the external drive is still mounted over it.
    if _run(["mount", "--bind", "/opt/vlaunch", str(UNDERLAY_MOUNT)]).returncode != 0:
        _print("could not reach the internal media directory")
        return 3
    try:
        target = UNDERLAY_MOUNT / "media"
        target.mkdir(parents=True, exist_ok=True)
        copied, total = _copy_library(media, target)
        os.chown(target, *_service_ids())
        os.chmod(target, 0o775)
        _print(f"copied {copied} files, {total} bytes back to internal storage")
    except OSError as exc:
        _print(f"could not copy the library back: {exc}")
        return 4
    finally:
        _run(["umount", str(UNDERLAY_MOUNT)])

    stopped = _run(["systemctl", "disable", "--now", MOUNT_UNIT.name])
    if stopped.returncode != 0 or _mount_source(cfgmod.media_dir()) == external:
        # Removing the unit while the drive is still mounted would leave the
        # library invisible after the next reboot, with the copies stranded
        # underneath a mount nothing brings back.
        _print(
            "the drive is still mounted, so it was left in place. "
            "Stop playback and try again, or unmount it by hand."
        )
        return 5

    MOUNT_UNIT.unlink(missing_ok=True)
    _run(["systemctl", "daemon-reload"])
    _print("the media library is back on internal storage")
    return 0


def _format(device_path: str, label: str) -> int:
    safe_label = "".join(c for c in label if c.isalnum() or c in " _-")[:16].strip() or "VLAUNCH"
    result = _run(["mkfs.ext4", "-F", "-L", safe_label, device_path], timeout=FORMAT_TIMEOUT)
    if result.returncode != 0:
        _print(f"format failed: {result.stderr.strip()[-300:]}")
        return 5
    _print(f"{device_path} formatted as ext4 with the label {safe_label}")
    return 0


def apply_staged() -> int:
    """Root side. Re-check everything before doing anything destructive."""
    try:
        payload = cfgmod.read_staged(request_path())
    except (OSError, ValueError) as exc:
        print(f"no usable storage request: {exc}", file=sys.stderr)
        return 2

    action = payload.get("action")
    device_path = payload.get("device", "")

    if action == "use-internal":
        return _use_internal()

    destructive = action in ("format", "use-external")
    ok, message = guard(device_path, destructive=destructive)
    if not ok:
        print(f"storage: {message}", file=sys.stderr)
        return 3

    device = _find(device_path)
    assert device is not None
    if payload.get("confirm") != device_path:
        print("storage: the confirmation did not match the device", file=sys.stderr)
        return 3

    if action == "format":
        return _format(device_path, payload.get("label", "VLAUNCH"))
    if action == "use-external":
        if device["mountpoint"]:
            _run(["umount", device_path])
        refreshed = _find(device_path)
        uuid = (refreshed or device).get("uuid") or ""
        if not uuid:
            print("storage: that partition has no filesystem, format it first", file=sys.stderr)
            return 4
        return _use_external(uuid, device_path)

    print(f"storage: unknown action {action!r}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    cfgmod.init_logging()
    parser = argparse.ArgumentParser(prog="app.storage", description="storage helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("devices", help="list block devices as JSON")
    sub.add_parser("usage", help="print media storage usage as JSON")
    sub.add_parser("apply-staged", help="apply the staged request, run as root")

    args = parser.parse_args(argv)
    if args.command == "devices":
        print(json.dumps(devices(), indent=2))
        return 0
    if args.command == "usage":
        print(json.dumps(usage(), indent=2))
        return 0
    if args.command == "apply-staged":
        return apply_staged()
    return 2


if __name__ == "__main__":
    sys.exit(main())
