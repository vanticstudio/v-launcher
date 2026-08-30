"""Storage inventory and the guards that keep the console off the system disk."""

from __future__ import annotations

import pytest

from app import storage


@pytest.fixture
def box(monkeypatch):
    from tests.conftest import FIXTURES

    monkeypatch.setenv("VLAUNCH_STORAGE_FIXTURE", str(FIXTURES / "disks"))
    monkeypatch.setattr(storage, "_root_source", lambda: "/dev/nvme0n1p2")
    monkeypatch.setattr(storage, "_mount_source", lambda path: "/dev/nvme0n1p2")


def _by_path(devices, path):
    return next(d for d in devices if d["path"] == path)


def test_partitions_are_listed_and_parent_disks_are_not_duplicated(box):
    paths = [d["path"] for d in storage.devices()]
    assert "/dev/nvme0n1" not in paths
    assert set(paths) == {"/dev/nvme0n1p1", "/dev/nvme0n1p2", "/dev/sda1", "/dev/sdb"}


def test_the_root_partition_is_marked_as_the_system_disk(box):
    root = _by_path(storage.devices(), "/dev/nvme0n1p2")
    assert root["holds_system"] is True
    assert root["usable"] is False
    assert "system disk" in root["reason"]


def test_the_efi_partition_is_off_limits_too(box):
    efi = _by_path(storage.devices(), "/dev/nvme0n1p1")
    assert efi["holds_system"] is True
    assert efi["usable"] is False


def test_a_usb_partition_is_offered(box):
    stick = _by_path(storage.devices(), "/dev/sda1")
    assert stick["removable"] is True
    assert stick["usable"] is True
    assert stick["fstype"] == "ext4"
    assert stick["label"] == "SIGNAGE"
    assert stick["model"] == "SanDisk Ultra Fit"
    assert stick["reason"] == ""


def test_a_write_protected_stick_is_not_offered(box):
    locked = _by_path(storage.devices(), "/dev/sdb")
    assert locked["read_only"] is True
    assert locked["usable"] is False


def test_removability_is_inherited_from_the_parent_disk(box):
    stick = _by_path(storage.devices(), "/dev/sda1")
    assert stick["transport"] == "usb"


# ---------------------------------------------------------------- guards


def test_guard_refuses_the_system_disk(box):
    ok, reason = storage.guard("/dev/nvme0n1p2", destructive=True)
    assert ok is False
    assert "system disk" in reason


def test_guard_refuses_the_efi_partition(box):
    assert storage.guard("/dev/nvme0n1p1", destructive=True)[0] is False


def test_guard_refuses_a_device_that_is_not_connected(box):
    ok, reason = storage.guard("/dev/sdz9", destructive=True)
    assert ok is False
    assert "not connected" in reason


def test_guard_refuses_a_write_protected_drive(box):
    ok, reason = storage.guard("/dev/sdb", destructive=True)
    assert ok is False
    assert "write protected" in reason


def test_guard_allows_a_healthy_usb_partition(box):
    assert storage.guard("/dev/sda1", destructive=True) == (True, "")


def test_guard_refuses_to_wipe_the_drive_holding_the_library(box, monkeypatch):
    monkeypatch.setattr(storage, "_mount_source", lambda path: "/dev/sda1")
    ok, reason = storage.guard("/dev/sda1", destructive=True)
    assert ok is False
    assert "media library" in reason


def test_that_same_drive_can_still_be_read_non_destructively(box, monkeypatch):
    monkeypatch.setattr(storage, "_mount_source", lambda path: "/dev/sda1")
    assert storage.guard("/dev/sda1", destructive=False) == (True, "")


# ---------------------------------------------------------------- usage


def test_usage_splits_videos_from_posters_and_leftovers(box):
    from app import config, media

    directory = config.media_dir()
    (directory / "clip.mp4").write_bytes(b"v" * 4096)
    (directory / "notes.txt").write_bytes(b"x" * 100)
    media.thumb_dir().mkdir(parents=True, exist_ok=True)
    (media.thumb_dir() / "clip.mp4.jpg").write_bytes(b"j" * 512)

    use = storage.usage()
    assert use["media_bytes"] == 4096
    assert use["thumb_bytes"] == 512
    assert use["other_bytes"] == 100
    assert use["file_count"] == 1
    assert use["free"] > 0


def test_usage_survives_an_empty_library(box):
    use = storage.usage()
    assert use["media_bytes"] == 0
    assert use["file_count"] == 0


def test_the_mount_unit_points_at_a_uuid_not_a_device_name():
    text = storage._mount_unit_text("ffff-1111-2222")
    assert "What=/dev/disk/by-uuid/ffff-1111-2222" in text
    assert "Where=/opt/vlaunch/media" in text
    assert "nofail" in text


def test_a_request_is_staged_where_only_the_helper_reads_it(box):
    path = storage.stage("format", device="/dev/sda1", confirm="/dev/sda1")
    assert path.exists()
    import json

    payload = json.loads(path.read_text())
    assert payload["action"] == "format"
    assert payload["confirm"] == "/dev/sda1"
