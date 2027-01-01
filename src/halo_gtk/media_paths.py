"""Configured filesystem destinations for saved Halo media."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import tempfile
import unicodedata
from pathlib import Path

import gi

gi.require_version("GioUnix", "2.0")

from gi.repository import Gio, GioUnix  # noqa: E402

from halo_gtk import config as _config  # noqa: E402
from halo_gtk.atomic_io import install_unique  # noqa: E402
from halo_gtk.media_staging import clean_folder, clear_staging, mark_staging  # noqa: E402

DEFAULT_SNAPSHOT_DIR = Path.home() / "Pictures" / "halo-gtk"
DEFAULT_VIDEO_DIR = Path.home() / "Videos" / "halo-gtk"
_FILE_MANAGER_DESKTOP_IDS = (
    "org.gnome.Nautilus.desktop",
    "org.kde.dolphin.desktop",
    "org.xfce.thunar.desktop",
    "thunar.desktop",
    "pcmanfm.desktop",
    "pcmanfm-qt.desktop",
    "nemo.desktop",
    "caja.desktop",
)


def snapshot_dir(camera_name: str | None = None) -> Path:
    """Return the configured snapshot directory, optionally scoped to a camera."""
    cfg = _config.load()
    path = _configured_path(cfg.get("snapshot_dir"), DEFAULT_SNAPSHOT_DIR)
    return _camera_scoped_path(path, camera_name, cfg)


def video_dir(camera_name: str | None = None) -> Path:
    """Return the configured recording download directory, optionally scoped to a camera."""
    cfg = _config.load()
    path = _configured_path(cfg.get("video_dir"), DEFAULT_VIDEO_DIR)
    return _camera_scoped_path(path, camera_name, cfg)


def should_open_after_save() -> bool:
    return bool(_config.load().get("open_folder_after_save", False))


def copy_video(source: Path, directory: Path, control) -> Path:
    """Copy a saved clip privately, checking cancellation before publication."""
    directory.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with (
            source.open("rb") as clip,
            tempfile.NamedTemporaryFile(
                dir=directory, prefix=".halo-gtk-save-", suffix=".part", delete=False
            ) as staged,
        ):
            temporary = Path(staged.name)
            mark_staging(staged.fileno())
            info = os.fstat(clip.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                raise OSError("No saved video to copy")
            while block := clip.read(256 * 1024):
                control.checkpoint()
                staged.write(block)
                control.progress(staged.tell(), info.st_size)
            if staged.tell() != info.st_size:
                raise OSError("The saved video changed during copying")
            staged.flush()
            os.fsync(staged.fileno())
        control.begin_commit()
        clear_staging(temporary)
        return install_unique(temporary, directory / source.name)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_unique_bytes(
    directory: Path, stem: str, suffix: str, payload: bytes, *, publish=None
) -> Path | None:
    """Stage privately and publish the finished file while its optional grant is current."""
    directory = Path(directory)
    _validate_filename_parts(stem, suffix)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{stem}{suffix}"
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=directory, prefix=".halo-gtk-save-", suffix=".part", delete=False
        ) as file:
            temp = Path(file.name)
            mark_staging(file.fileno())
            _write_all(file, payload)
            file.flush()
            os.fsync(file.fileno())
        clear_staging(temp)
        if publish is None:
            return install_unique(temp, destination)
        installed = None

        def commit():
            nonlocal installed
            installed = install_unique(temp, destination)

        publish(commit)
        return installed
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def open_folder(path: Path) -> None:
    folder = path.resolve()
    uri = folder.as_uri()
    for desktop_id in _FILE_MANAGER_DESKTOP_IDS:
        app = GioUnix.DesktopAppInfo.new(desktop_id)
        if app is None:
            continue
        app.launch_uris([uri], None)
        return
    Gio.AppInfo.launch_default_for_uri(uri, None)


def _configured_path(value, default: Path) -> Path:
    text = str(value or "").strip()
    return Path(text).expanduser() if text else default


def _camera_scoped_path(path: Path, camera_name: str | None, cfg: dict) -> Path:
    if camera_name and cfg.get("create_camera_subfolders", False):
        return path / _safe_folder_name(camera_name)
    return path


def _safe_folder_name(name: str) -> str:
    cleaned = re.sub(r"[\\/:\0]+", "-", name.strip())
    cleaned = "".join(
        char for char in cleaned if unicodedata.category(char) not in {"Cf", "Cc", "Cs"}
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned.encode("utf-8")[:200].decode("utf-8", "ignore").rstrip(" .") or "Camera"


def _validate_filename_parts(stem: str, suffix: str) -> None:
    if not stem or Path(stem).name != stem:
        raise ValueError("Media filename stem must be a non-empty basename")
    if not suffix.startswith(".") or Path(suffix).name != suffix:
        raise ValueError("Media filename suffix must be a file extension")


def _write_all(handle, payload: bytes) -> None:
    handle.write(payload)


def clean_stale_media() -> None:
    """Sweep only configured save locations and known local archive folders."""
    from halo_gtk import favorites

    cfg = _config.load()
    for folder in {
        _configured_path(cfg.get("snapshot_dir"), DEFAULT_SNAPSHOT_DIR),
        _configured_path(cfg.get("video_dir"), DEFAULT_VIDEO_DIR),
    }:
        if not folder.is_absolute() or folder.is_symlink() or folder.parent == folder:
            continue
        clean_folder(folder)
        if cfg.get("create_camera_subfolders"):
            with contextlib.suppress(OSError):
                for child in folder.iterdir():
                    if child.is_dir():
                        clean_folder(child)
    with contextlib.suppress(OSError):
        for archive in favorites.local_archive_roots():
            if not os.path.lexists(archive / ".pending-add.json"):
                clean_folder(archive / "videos")
