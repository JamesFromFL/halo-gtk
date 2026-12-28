"""Coalesced, cancellable background reads owned by a single GTK view.

Never use this for commands or writes. A replacement drops the previous request.
Only the view's main context changes the active and pending slots.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

from gi.repository import GLib

_log = logging.getLogger(__name__)


class ReadState(Enum):
    READY = auto()
    DENIED = auto()
    UNAVAILABLE = auto()


@dataclass(frozen=True)
class ReadResult:
    state: ReadState
    value: Any = None

    @property
    def message(self):
        if self.state is ReadState.DENIED:
            return "Ring denied access. Check your account permissions."
        return "Check your connection and retry."


@dataclass
class _Request:
    read: Callable[[threading.Event], Any]
    deliver: Callable[[ReadResult], None] | None
    cancelled: threading.Event = field(default_factory=threading.Event)

    def cancel(self):
        self.cancelled.set()
        self.deliver = None


class LatestRead:
    """One active job, one replaceable pending read and one GTK handoff."""

    def __init__(self, name: str):
        self.name = name
        self._active: _Request | None = None
        self._pending: _Request | None = None

    def cancel(self):
        if self._active:
            self._active.cancel()
        if self._pending:
            self._pending.cancel()
            self._pending = None

    def start(self, read, deliver):
        self.cancel()
        job = _Request(read, deliver)
        if self._active is None:
            self._launch(job)
        else:
            self._pending = job
        return job.cancelled

    def _launch(self, job):
        self._active = job
        try:
            threading.Thread(name=self.name, target=self._run, args=(job,), daemon=True).start()
        except RuntimeError:
            self._finish(job, ReadResult(ReadState.UNAVAILABLE))

    def _run(self, job):
        result = ReadResult(ReadState.UNAVAILABLE)
        if not job.cancelled.is_set():
            try:
                result = ReadResult(ReadState.READY, job.read(job.cancelled))
            except PermissionError:
                result = ReadResult(ReadState.DENIED)
            except Exception as error:
                # The SDK may raise transport-specific errors containing user data.
                _log.warning("%s failed (%s)", self.name, type(error).__name__)
        GLib.idle_add(self._finish, job, result)

    def _finish(self, job, result):
        if job is not self._active:
            return GLib.SOURCE_REMOVE
        self._active = None
        if self._pending:
            pending, self._pending = self._pending, None
            self._launch(pending)
        elif job.deliver and not job.cancelled.is_set():
            job.deliver(result)
        return GLib.SOURCE_REMOVE
