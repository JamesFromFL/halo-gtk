import errno
import os
import socket
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from halo_gtk import favorites, history_page, http_download, media_paths, media_staging


def test_filename_uses_local_event_time_and_camera(monkeypatch):
    stamp = datetime(2025, 8, 1, 15, 42, tzinfo=UTC)
    row = {
        "id": 42,
        "device_id": 1,
        "camera_name": "Test Camera",
        "kind": "motion",
        "created_at": stamp.isoformat(),
    }
    local = stamp.astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    assert favorites.video_filename(row).startswith(local + "_1_test-camera_")
    assert (
        favorites.video_filename(row, download_camera="Test Camera")
        == f"{local}_test-camera_motion.mp4"
    )


def test_media_names_are_byte_bounded_and_drop_control_characters():
    camera = "safe\u202e\x07" + "π" * 200 + "video" * 200
    folder = media_paths._safe_folder_name(camera)
    assert len(folder.encode()) <= 200
    assert "\u202e" not in folder and "\x07" not in folder
    name = favorites.video_filename({"id": 42, "device_id": 1, "camera_name": camera})
    assert len(name.encode()) <= 240 and name.endswith("_42.mp4")


@pytest.mark.asyncio
async def test_favorite_save_without_hardlinks_uses_exclusive_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(favorites, "archive_directory", lambda: tmp_path)
    monkeypatch.setattr(favorites, "request_reconcile", Mock())

    async def write(_url, dest, **_kwargs):
        dest.write_bytes(b"video")

    monkeypatch.setattr(favorites, "async_download_https", write)
    monkeypatch.setattr(
        favorites.os, "link", Mock(side_effect=OSError(errno.EOPNOTSUPP, "unsupported"))
    )
    row = {"id": 42, "device_id": 1}
    result = await favorites.async_add_favorite(row, "synthetic")
    path = Path(result["video_path"])
    assert path.read_bytes() == b"video"
    with pytest.raises(FileExistsError):
        favorites._publish_video(path, path)
    assert path.read_bytes() == b"video"


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "169.254.1.2", "10.43.0.1", "::1", "::ffff:192.168.0.1", "fe80::12"]
)
def test_resolved_download_destination_must_be_public(host):
    address = (
        socket.AF_INET6 if ":" in host else socket.AF_INET,
        socket.SOCK_STREAM,
        6,
        "",
        (host, 443),
    )
    with pytest.raises(http_download.DownloadError):
        http_download._public_socket(address)
    authority = f"[{host}]" if ":" in host else host
    with pytest.raises(http_download.DownloadError):
        http_download._validated_https_url(f"https://{authority}/video")


def test_startup_cleanup_selects_only_old_owned_staging_files(monkeypatch, tmp_path):
    root = tmp_path / "favorites"
    profile = root / "profiles" / ("a" * 32)
    videos = profile / "videos"
    videos.mkdir(parents=True)
    monkeypatch.setattr(favorites, "FAVORITES_DIR", root)
    monkeypatch.setattr(
        media_paths._config,
        "load",
        lambda: {"video_dir": str(tmp_path), "snapshot_dir": str(tmp_path)},
    )
    old = tmp_path / ".halo-gtk-save-123abcde.part"
    fresh = tmp_path / ".halo-gtk-save-123abcdf.part"
    unknown = tmp_path / ".somebody-123abcde.part"
    staged = videos / ".download-123abcde.part"
    unmarked = tmp_path / ".halo-gtk-save-unmarked.part"
    active = tmp_path / ".halo-gtk-save-running1.part"
    for path in (old, unknown, staged, unmarked, active):
        with path.open("w") as handle:
            handle.write("stale")
            if path != unmarked:
                media_staging.mark_staging(handle.fileno())
        os.utime(path, (1, 1))
        if path not in (active, unmarked):
            try:
                value = os.getxattr(path, media_staging._MARKER)
            except OSError:
                pytest.skip("filesystem lacks extended attributes")
            os.setxattr(path, media_staging._MARKER, b"2147483647:" + value.split(b":", 1)[1])
    fresh.write_text("active")
    link = tmp_path / ".halo-gtk-save-123abcdg.part"
    link.symlink_to(unknown)
    (profile / ".pending-add.json").write_text("{}")
    media_paths.clean_stale_media()
    assert not old.exists() and unknown.exists() and link.is_symlink() and fresh.exists()
    assert staged.exists() and active.exists() and unmarked.exists()
    (profile / ".pending-add.json").unlink()
    media_paths.clean_stale_media()
    assert not staged.exists()


def test_save_feedback_identifies_common_causes_without_exception_text():
    errors = [
        TimeoutError("secret"),
        PermissionError("secret"),
        OSError(errno.ENOSPC, "secret"),
        FileNotFoundError("secret"),
        http_download.DownloadError("secret"),
        Exception("secret"),
    ]
    messages = [history_page._save_failure_message(error) for error in errors]
    assert len(set(messages)) == len(errors)
    assert not any("secret" in message for message in messages)
