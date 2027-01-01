"""Normalize Ring event names across history and push payload generations."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from ring_doorbell.const import (
    KIND_DING,
    KIND_MOTION,
    PUSH_ACTION_DING,
    PUSH_ACTION_INTERCOM_UNLOCK,
    PUSH_ACTION_MOTION,
    PUSH_NOTIFICATION_DING,
    PUSH_NOTIFICATION_INTERCOM,
    PUSH_NOTIFICATION_INTERCOM_UNLOCK,
    PUSH_NOTIFICATION_MOTION,
)

_MOTION_KINDS = frozenset(
    str(kind).casefold() for kind in (KIND_MOTION, PUSH_ACTION_MOTION, PUSH_NOTIFICATION_MOTION)
)
_DING_KINDS = frozenset(
    str(kind).casefold()
    for kind in (KIND_DING, PUSH_ACTION_DING, PUSH_NOTIFICATION_DING, PUSH_NOTIFICATION_INTERCOM)
)

_UNLOCK_KINDS = frozenset(
    str(kind).casefold()
    for kind in ("intercom_unlock", PUSH_ACTION_INTERCOM_UNLOCK, PUSH_NOTIFICATION_INTERCOM_UNLOCK)
)


def event_field(event, name: str, default=None):
    if isinstance(event, Mapping):
        return event.get(name, default)
    return getattr(event, name, default)


@dataclass(frozen=True, slots=True)
class CameraEvent:
    """Detach the camera fields needed by GTK from a mutable SDK payload."""

    kind: str
    doorbot_id: int | str | None
    id: int | str | None
    now: float
    expires_in: float
    device_name: str


def camera_event(event) -> CameraEvent:
    return CameraEvent(
        normalized_event_kind(event),
        event_field(event, "doorbot_id"),
        event_field(event, "id"),
        event_field(event, "now", 0),
        event_field(event, "expires_in", 0),
        event_field(event, "device_name")
        or event_field(event, "doorbot_description")
        or "Ring device",
    )


def normalized_event_kind(event_or_kind: Any) -> str:
    """Return Halo's stable event kind for a Ring object, mapping, or raw name."""
    if isinstance(event_or_kind, Mapping):
        value = event_or_kind.get("kind")
    elif isinstance(event_or_kind, str):
        value = event_or_kind
    else:
        value = getattr(event_or_kind, "kind", None)
    kind = str(value or "").casefold()
    if kind in _UNLOCK_KINDS:
        return "intercom_unlock"
    if kind in _MOTION_KINDS:
        return KIND_MOTION
    if kind in _DING_KINDS:
        return KIND_DING
    return kind


@dataclass(frozen=True, slots=True)
class RecentAlert:
    device_id: int
    event_id: int | None
    kind: str
    received: datetime


def _positive_id(value):
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        return int(value) or None
    return None


def active_intercom_alerts(rows, now: float) -> list[dict]:
    """Keep live handset dings separate from camera enrichment and media."""
    alerts = []
    for row in rows:
        if not isinstance(row, Mapping) or normalized_event_kind(row) != "ding":
            continue
        kind = row.get("device_kind")
        if not isinstance(kind, str) or not kind.startswith("intercom_"):
            continue
        device, event_id = _positive_id(row.get("doorbot_id")), _positive_id(row.get("id"))
        start, duration = row.get("now"), row.get("expires_in")
        if (
            not device
            or not event_id
            or type(start) not in (int, float)
            or type(duration) not in (int, float)
        ):
            continue
        try:
            if (
                0 < start <= now + 300
                and duration > 0
                and now < start + duration
                and isfinite(start + duration)
            ):
                alerts.append(
                    dict(
                        doorbot_id=device,
                        id=event_id,
                        device_kind=kind,
                        kind="ding",
                        now=start,
                        is_update=row.get("is_update"),
                    )
                )
        except OverflowError:
            continue
    return alerts


def active_camera_alerts(rows, device_ids, now: float) -> list[CameraEvent]:
    """Read only unexpired camera events from Ring's active dings response."""
    if not isinstance(rows, list):
        raise ValueError("Unexpected active alerts response")
    cameras = {_positive_id(value) for value in device_ids}
    alerts = []
    for row in rows:
        if not isinstance(row, Mapping) or normalized_event_kind(row) not in {"ding", "motion"}:
            continue
        camera = _positive_id(row.get("doorbot_id"))
        if not camera or camera not in cameras or not _positive_id(row.get("id")):
            continue
        if str(row.get("device_kind", "")).startswith("intercom_"):
            continue
        start, duration = row.get("now"), row.get("expires_in")
        if type(start) not in (int, float) or type(duration) not in (int, float):
            continue
        try:
            expiry = start + duration
            if 0 < start <= now < expiry and isfinite(expiry):
                alerts.append(camera_event(row))
        except OverflowError:
            continue
    return alerts


class RecentCameraActivity:
    """One client's recent alert receipts, without images, device names or URLs."""

    def __init__(self):
        self._lock = threading.Lock()
        self._alerts = deque(maxlen=24)
        self._connected = False
        self._gap = False

    def connection(self, connected: bool):
        with self._lock:
            if not connected and (self._connected or self._alerts):
                self._gap = True
            self._connected = connected

    def record(self, event):
        kind = normalized_event_kind(event)
        device_id = _positive_id(event_field(event, "doorbot_id"))
        if kind not in {"ding", "motion"} or device_id is None:
            return
        event_id = _positive_id(event_field(event, "id"))
        receipt = RecentAlert(device_id, event_id, kind, datetime.now().astimezone())
        with self._lock:
            if event_id is not None:
                for old in self._alerts:
                    if old.device_id == device_id and old.event_id == event_id:
                        self._alerts.remove(old)
                        break
            self._alerts.appendleft(receipt)

    def snapshot(self):
        with self._lock:
            return tuple(self._alerts), self._connected, self._gap

    def clear(self):
        with self._lock:
            self._alerts.clear()
            self._connected = self._gap = False
