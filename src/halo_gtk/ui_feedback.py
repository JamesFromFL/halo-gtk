"""Small GTK-main-context helpers for operation outcomes."""

from __future__ import annotations

import logging
import threading
import weakref

from gi.repository import GLib


def weak_idle_callback(method):
    """Deliver a worker result on GTK without retaining a retired dialog."""
    reference = weakref.WeakMethod(method)

    def deliver(result):
        callback = reference()
        if callback is not None:
            callback(result)
        return GLib.SOURCE_REMOVE

    return lambda result: GLib.idle_add(deliver, result)


def save_device_preferences(store, account, identity, completed, **values):
    """Save captured local values off GTK, without keeping the dialog alive."""
    publish = weak_idle_callback(completed)

    def worker():
        try:
            store.set(account, *identity, **values)
        except (OSError, ValueError, RecursionError):
            publish(False)
        else:
            publish(True)

    try:
        threading.Thread(target=worker, name="halo-device-settings", daemon=True).start()
    except RuntimeError:
        publish(False)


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
