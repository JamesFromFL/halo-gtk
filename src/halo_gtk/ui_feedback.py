"""Small GTK-main-context helpers for operation outcomes."""

from __future__ import annotations

import logging


def save_preferences(write, report, *, restore=None, subject="settings") -> bool:
    """Apply side effects only when a local preference write has succeeded."""
    try:
        write()
    except (OSError, ValueError, RecursionError) as error:
        logging.getLogger(__name__).warning("Could not save %s (%s)", subject, type(error).__name__)
        if restore is not None:
            restore()
        report(f"Could not save {subject}. Check the file, free space and folder permissions.")
        return False
    return True


def show_toast(widget, message: str) -> None:
    root = widget.get_root()
    if root is not None and callable(getattr(root, "show_toast", None)):
        root.show_toast(message)
