"""Normalize Ring event names across history and push payload generations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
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
