"""Non-secret desktop state for startup recovery and incomplete sign-outs."""

from __future__ import annotations

import logging
from datetime import datetime

from halo_gtk import storage_paths
from halo_gtk.atomic_io import atomic_write_text

_log = logging.getLogger(__name__)
_state = storage_paths.state_dir()
_clearing = False
_last_connection: datetime | None = None


def cleanup_pending() -> bool:
    if _clearing:
        return True
    try:
        (_state / "sign-out.pending").stat()
    except FileNotFoundError:
        return False
    except OSError:
        # An inaccessible state directory may hide a pending marker.
        return True
    return True


def begin_cleanup() -> None:
    """Called on the ordered credential worker before erasing any secrets."""
    global _clearing, _last_connection
    _clearing = True
    _last_connection = None
    try:
        atomic_write_text(_state / "sign-out.pending", "pending\n", prefix=".sign-out-")
    except OSError:
        # Keep trying every deletion, even if the local state disk is full.
        _log.warning("Could not persist the pending sign-out marker")


def finish_cleanup() -> None:
    global _clearing
    (_state / "last-event-connection").unlink(missing_ok=True)
    (_state / "sign-out.pending").unlink(missing_ok=True)
    _clearing = False


def load_connection_time() -> None:
    global _last_connection
    try:
        with (_state / "last-event-connection").open("r", encoding="utf-8") as stream:
            _last_connection = datetime.fromisoformat(stream.read(64)).astimezone()
    except (OSError, ValueError, OverflowError):
        _last_connection = None


def record_connection(when: datetime) -> None:
    """Only record a timestamp, never email, device or event details."""
    global _last_connection
    _last_connection = when
    try:
        atomic_write_text(_state / "last-event-connection", when.isoformat(), prefix=".events-")
    except OSError:
        _log.debug("Could not save the last event connection time")


def last_connection_label() -> str:
    if _last_connection is None:
        return "No previous event connection recorded."
    return f"Last event connection on this desktop: {_last_connection.astimezone():%x %X}."
