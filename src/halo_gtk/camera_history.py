"""Bounded reads and per-camera pagination, independent of the GTK timeline."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from halo_gtk.camera_privacy import CAMERA_FAMILIES
from halo_gtk.ring_events import normalized_event_kind

_log = logging.getLogger(__name__)
_HISTORY_RAW_LIMIT = 50
_HISTORY_CONCURRENCY = 3
_HISTORY_PAGE_TIMEOUT = 24.0
_HISTORY_CAMERA_TIMEOUT = 8.0


@dataclass
class CameraHistoryPage:
    devices: list
    events: list[dict[str, Any]] = field(default_factory=list)
    cursors: dict[int, int] = field(default_factory=dict)
    exhausted: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)


async def read_camera_page(
    devices,
    stop_event,
    limit: int,
    *,
    kind: str | None = None,
    older_than: int | dict[int, int] | None = None,
    device_ids: set[int] | None = None,
    cancel_event: threading.Event | None = None,
) -> CameraHistoryPage:
    """Read at most one bounded raw page per camera, even for sparse filters.

    The SDK's enforce_limit doubles the request on every miss. Always use
    the oldest raw ID as the next cursor, even when there are no matches.
    """
    cameras = [device for device in devices if getattr(device, "family", None) in CAMERA_FAMILIES]
    page = CameraHistoryPage(cameras)
    if device_ids is not None:
        page.exhausted.update(device_ids - {device.id for device in cameras})
    slots = asyncio.Semaphore(_HISTORY_CONCURRENCY)
    raw_limit = max(1, min(limit, _HISTORY_RAW_LIMIT))
    wanted = normalized_event_kind(kind) if kind else None

    def cancelled():
        return stop_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    async def read_camera(device):
        device_id = device.id
        cursor = older_than.get(device_id) if isinstance(older_than, dict) else older_than
        kwargs = {"limit": raw_limit}
        if cursor is not None:
            kwargs["older_than"] = cursor
        try:
            async with slots:
                if cancelled():
                    return
                async with asyncio.timeout(_HISTORY_CAMERA_TIMEOUT):
                    raw = await device.async_history(**kwargs)
            oldest = None
            matched = []
            for event in raw[:raw_limit]:
                event_id = event.get("id") if isinstance(event, dict) else None
                if (
                    isinstance(event_id, str)
                    and event_id.isascii()
                    and event_id.isdigit()
                    and len(event_id) <= 20
                ):
                    event_id = int(event_id)
                if type(event_id) is not int or event_id <= 0:
                    continue
                oldest = event_id if oldest is None else min(oldest, event_id)
                if wanted is None or normalized_event_kind(event) == wanted:
                    matched.append(dict(event, _device=device))
        except Exception as exc:
            page.failed.add(device_id)
            _log.debug("Camera history fetch failed (%s)", type(exc).__name__)
            return
        page.events.extend(matched)
        if oldest is None or (cursor is not None and oldest >= cursor):
            page.exhausted.add(device_id)
        else:
            page.cursors[device_id] = oldest

    # A slow camera cannot discard results from its peers. Cancel outstanding
    # calls, including semaphore waiters, on navigation or the page deadline.
    async with asyncio.TaskGroup() as group:
        requests = {
            group.create_task(read_camera(device)): device.id
            for device in cameras
            if device_ids is None or device.id in device_ids
        }
        pending = set(requests)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HISTORY_PAGE_TIMEOUT
        while pending:
            remaining = deadline - loop.time()
            if cancelled() or remaining <= 0:
                for task in pending:
                    task.cancel()
                    page.failed.add(requests[task])
                break
            _, pending = await asyncio.wait(pending, timeout=min(remaining, 0.1))
    return page
