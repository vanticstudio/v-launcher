"""Media naming, path safety, disk checks and probe summaries."""

from __future__ import annotations

from app import config, media


def test_sanitize_keeps_a_normal_name():
    assert media.sanitize_name("Loop Video.mp4") == "Loop Video.mp4"


def test_sanitize_strips_a_path():
    assert media.sanitize_name("../../etc/passwd.mp4") == "passwd.mp4"
    assert media.sanitize_name("/var/tmp/clip.mkv") == "clip.mkv"
    assert media.sanitize_name("C:\\videos\\clip.mov") == "clip.mov"


def test_sanitize_rejects_a_disallowed_extension():
    assert media.sanitize_name("payload.sh") is None
    assert media.sanitize_name("clip.mp3") is None
    assert media.sanitize_name("noextension") is None
    assert media.sanitize_name("") is None


def test_sanitize_lowercases_the_extension():
    assert media.sanitize_name("CLIP.MP4") == "CLIP.mp4"


def test_sanitize_replaces_awkward_characters():
    assert media.sanitize_name("a;b|c$d.mp4") == "a_b_c_d.mp4"


def test_sanitize_handles_a_name_that_is_only_punctuation():
    assert media.sanitize_name("$$$.mp4") == "video.mp4"


def test_sanitize_truncates_a_very_long_name():
    name = media.sanitize_name("x" * 400 + ".mp4")
    assert name is not None
    assert len(name) <= media.MAX_NAME_LENGTH


def test_unique_name_adds_a_suffix():
    directory = config.media_dir()
    (directory / "clip.mp4").write_bytes(b"")
    assert media.unique_name("clip.mp4") == "clip-2.mp4"
    (directory / "clip-2.mp4").write_bytes(b"")
    assert media.unique_name("clip.mp4") == "clip-3.mp4"


def test_unique_name_leaves_a_free_name_alone():
    assert media.unique_name("nothing-here.mp4") == "nothing-here.mp4"


def test_resolve_refuses_to_leave_the_media_directory():
    assert media.resolve("../config.json") is None
    assert media.resolve("/etc/passwd") is None
    assert media.resolve("..") is None
    assert media.resolve("") is None


def test_resolve_refuses_a_symlink_out_of_the_directory(tmp_path):
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"x")
    link = config.media_dir() / "link.mp4"
    link.symlink_to(outside)
    assert media.resolve("link.mp4") is None


def test_resolve_finds_a_real_file():
    (config.media_dir() / "clip.mp4").write_bytes(b"x")
    found = media.resolve("clip.mp4")
    assert found is not None and found.name == "clip.mp4"


def test_summarise_reads_the_first_real_video_stream():
    probe = {
        "format": {"duration": "12.5"},
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg"},
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }
    info = media.summarise(probe)
    assert info["has_video"] is True
    assert info["width"] == 1920
    assert info["video_codec"] == "h264"
    assert info["audio_codec"] == "aac"
    assert info["duration"] == 12.5


def test_summarise_rejects_an_audio_only_file():
    probe = {"format": {"duration": "3"}, "streams": [{"codec_type": "audio"}]}
    assert media.summarise(probe)["has_video"] is False


def test_summarise_survives_an_empty_probe():
    info = media.summarise({})
    assert info["has_video"] is False
    assert info["duration"] is None


def test_summarise_survives_a_missing_duration():
    probe = {"format": {}, "streams": [{"codec_type": "video", "width": 4, "height": 4}]}
    assert media.summarise(probe)["duration"] is None


def test_space_check_rejects_a_file_that_will_not_fit():
    free = media.disk_free()["free"]
    ok, message = media.space_check(free)
    assert ok is False
    assert "free" in message


def test_space_check_accepts_a_small_file():
    ok, _ = media.space_check(1024)
    assert ok is True


def test_human_size_reads_well():
    assert media.human_size(512) == "512 B"
    assert media.human_size(1536) == "1.5 KB"
    assert media.human_size(3 * 1024**3) == "3.0 GB"


def test_delete_removes_a_file():
    (config.media_dir() / "clip.mp4").write_bytes(b"x")
    ok, _ = media.delete("clip.mp4")
    assert ok is True
    assert not (config.media_dir() / "clip.mp4").exists()


def test_delete_refuses_a_path():
    ok, _ = media.delete("../config.json")
    assert ok is False


def test_cleanup_partials_only_touches_old_ones():
    directory = config.media_dir()
    fresh = directory / ".upload-1-2.part"
    fresh.write_bytes(b"x")
    media.cleanup_partials(max_age_seconds=3600)
    assert fresh.exists()
    media.cleanup_partials(max_age_seconds=-1)
    assert not fresh.exists()


def test_listing_ignores_files_that_are_not_media():
    directory = config.media_dir()
    (directory / "notes.txt").write_bytes(b"x")
    (directory / ".upload-1-2.part").write_bytes(b"x")
    assert media.listing() == []


def test_new_temp_path_lives_beside_the_media():
    assert media.new_temp_path().parent == config.media_dir()


def test_a_rejected_boost_hands_the_slot_straight_back():
    """Two taps on a phone are two threads. The slot is claimed atomically, and
    a request that never starts a job has to release it or the next attempt is
    refused forever."""
    assert media.boost_status()["state"] == "idle"
    ok, message = media.start_boost("nothing-here.mp4")
    assert ok is False
    assert media.boost_status()["state"] == "idle"


def test_the_boost_slot_is_claimed_atomically():
    assert media._claim_boost() is True
    assert media._claim_boost() is False
    media._release_boost()
    assert media._claim_boost() is True
    media._release_boost()


def test_delete_many_reports_what_went_and_what_did_not():
    directory = config.media_dir()
    (directory / "one.mp4").write_bytes(b"x")
    (directory / "two.mp4").write_bytes(b"x")
    removed, failed = media.delete_many(["one.mp4", "two.mp4", "ghost.mp4"])
    assert set(removed) == {"one.mp4", "two.mp4"}
    assert failed == ["ghost.mp4"]


def test_rename_keeps_the_file_inside_the_library():
    (config.media_dir() / "clip.mp4").write_bytes(b"x")
    ok, final, _ = media.rename("clip.mp4", "../escaped.mp4")
    assert ok is True
    assert final == "escaped.mp4"
    assert (config.media_dir() / "escaped.mp4").exists()


def test_rename_refuses_to_drop_the_extension():
    (config.media_dir() / "clip.mp4").write_bytes(b"x")
    ok, _, message = media.rename("clip.mp4", "clip.sh")
    assert ok is False
    assert "extension" in message


def test_rename_avoids_a_collision():
    (config.media_dir() / "a.mp4").write_bytes(b"x")
    (config.media_dir() / "b.mp4").write_bytes(b"x")
    ok, final, _ = media.rename("a.mp4", "b.mp4")
    assert ok is True
    assert final == "b-2.mp4"


def test_thumbnails_live_beside_the_library_and_are_named_safely():
    path = media.thumb_path("odd name;rm -rf.mp4")
    assert path.parent == media.thumb_dir()
    assert ";" not in path.name
    assert path.name.endswith(".jpg")


def test_pruning_drops_posters_for_clips_that_have_gone():
    media.thumb_dir().mkdir(parents=True, exist_ok=True)
    (config.media_dir() / "kept.mp4").write_bytes(b"x")
    media.thumb_path("kept.mp4").write_bytes(b"j")
    media.thumb_path("gone.mp4").write_bytes(b"j")
    media.prune_thumbnails()
    assert media.thumb_path("kept.mp4").exists()
    assert not media.thumb_path("gone.mp4").exists()
