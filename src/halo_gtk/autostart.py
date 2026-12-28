"""User autostart integration."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from halo_gtk import APP_ID, storage_paths
from halo_gtk.atomic_io import atomic_write_text
from halo_gtk.desktop_entry import quote_exec_argument

AUTOSTART_DIR = storage_paths.autostart_dir()
AUTOSTART_FILE = AUTOSTART_DIR / f"{APP_ID}.desktop"


def is_supported() -> bool:
    # A sandbox-local .desktop file does not configure host session startup.
    # Keep this unavailable until the Background portal is qualified.
    return not Path("/.flatpak-info").is_file()


def _launcher() -> Path:
    # Both native installers own this path, independent of the login PATH.
    return Path.home() / ".local/bin/halo-gtk"


def _entry(*, background: bool) -> str:
    quoted = quote_exec_argument(str(_launcher()))
    exec_command = f"{quoted} --background" if background else quoted
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=Halo",
            "Comment=Start Halo",
            f"Exec={exec_command}",
            f"Icon={APP_ID}",
            "Terminal=false",
            "X-GNOME-Autostart-enabled=true",
            "",
        ]
    )


def _owned_entry() -> str | None:
    try:
        info = AUTOSTART_FILE.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536:
            return None
        contents = AUTOSTART_FILE.read_bytes()
    except OSError:
        return None
    for background in (True, False):
        entry = _entry(background=background)
        if contents == entry.encode():
            return entry
    return None


def is_enabled() -> bool:
    return is_supported() and _owned_entry() is not None


def set_enabled(enabled: bool, *, background: bool = False) -> None:
    if not is_supported():
        if enabled:
            raise OSError("Login startup is unavailable in this Flatpak build")
        return
    current = _owned_entry()
    if not enabled:
        if current is not None:
            AUTOSTART_FILE.unlink(missing_ok=True)
        return
    if current is None and os.path.lexists(AUTOSTART_FILE):
        raise FileExistsError("A custom login entry already exists")
    content = _entry(background=background)
    if content == current:
        return
    AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        AUTOSTART_FILE,
        content,
        prefix=f".{AUTOSTART_FILE.name}-",
        mode=0o644,
    )
