"""Mark Halo's private save files for conservative cleanup after a crash."""

from __future__ import annotations

import contextlib
import os
import stat
import time
from pathlib import Path

_MARKER = "user.halo-gtk-staging"


def mark_staging(fd: int) -> None:
    # Unsupported filesystems can still save normally, but won't be swept.
    with contextlib.suppress(OSError):
        info = os.fstat(fd)
        os.setxattr(fd, _MARKER, f"{os.getpid()}:{info.st_dev}:{info.st_ino}".encode())


def clear_staging(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.removexattr(path, _MARKER, follow_symlinks=False)


def clean_folder(folder: Path) -> None:
    """Retain ambiguous names, active writers, links and all unmarked files."""
    if folder.is_symlink() or not Path("/proc/self").is_dir():
        return
    cutoff = time.time() - 86400
    with contextlib.suppress(OSError):
        for path in folder.iterdir():
            if (
                not path.name.startswith((".halo-gtk-save-", ".download-"))
                or path.suffix != ".part"
            ):
                continue
            with contextlib.suppress(OSError, ValueError):
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or info.st_mtime >= cutoff
                ):
                    continue
                marker = os.getxattr(path, _MARKER, follow_symlinks=False)
                pid, dev, inode = map(int, marker.split(b":"))
                if (
                    (dev, inode) != (info.st_dev, info.st_ino)
                    or pid <= 0
                    or Path(f"/proc/{pid}").exists()
                ):
                    continue
                if path.lstat() == info:
                    path.unlink()
