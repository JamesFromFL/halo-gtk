"""Web Push headers and Ring event compatibility for the locked receivers."""

from __future__ import annotations

import base64
import inspect
import json
import logging
import re
import time
from datetime import UTC, datetime
from functools import wraps

from halo_gtk.sdk_compat import Adapter, checked_adapter

_log = logging.getLogger(__name__)


def _canonical_header(header: str, name: str) -> str:
    for group in header.split(","):
        for part in group.split(";"):
            key, separator, value = part.partition("=")
            if not separator or key.strip().lower() != name:
                continue
            value = value.strip().removeprefix('"').removesuffix('"').rstrip("=")
            if not value:
                break
            value += "=" * (-len(value) % 4)
            base64.b64decode(value, altchars=b"-_", validate=True)
            return f"{name}={value}"
    raise ValueError("Required Web Push header parameter is missing")


@checked_adapter(Adapter.PUSH, "firebase-messaging")
def install_fcm_header_compatibility() -> bool:
    # https://github.com/sdb9696/firebase-messaging/pull/46
    # Keep the SDK's authenticated payload decryption and message acknowledgment.
    from cryptography.exceptions import InvalidTag
    from firebase_messaging import FcmPushClient
    from http_ece import ECEException

    handle_data_message = getattr(FcmPushClient, "_handle_data_message", None)
    if getattr(handle_data_message, "_halo_header_compatibility", False):
        return True

    code = getattr(handle_data_message, "__code__", None)
    dispatch = getattr(FcmPushClient, "_handle_message", None)
    dispatch_code = getattr(inspect.unwrap(dispatch), "__code__", None)
    if (
        code is None
        or code.co_varnames[:2] != ("self", "msg")
        or code.co_argcount != 2
        or inspect.iscoroutinefunction(handle_data_message)
        or not {"_app_data_by_key", "_decrypt_raw_data"}.issubset(code.co_names)
        or not inspect.iscoroutinefunction(dispatch)
        or dispatch_code is None
        or not {"_handle_data_message", "_send_selective_ack"}.issubset(dispatch_code.co_names)
    ):
        return False

    @wraps(handle_data_message)
    def handle(receiver, message):
        fields = {}
        for field in message.app_data:
            fields.setdefault(field.key, field)
        kind = fields.get("message_type")
        if kind is not None and kind.value == "deleted_messages":
            return handle_data_message(receiver, message)

        replaced = []
        try:
            if not {"crypto-key", "encryption", "subtype"} <= fields.keys():
                raise ValueError("Required Web Push metadata is missing")
            for header, name in (("crypto-key", "dh"), ("encryption", "salt")):
                field = fields[header]
                original = field.value
                field.value = _canonical_header(original, name)
                replaced.append((field, original))
            return handle_data_message(receiver, message)
        except (ValueError, ECEException, InvalidTag) as error:
            # _handle_message still acknowledges the stanza so a bad payload
            # cannot be redelivered on every reconnect.
            _log.warning("Skipped an unreadable Ring push event (%s)", type(error).__name__)
        finally:
            for field, original in replaced:
                field.value = original

    if not getattr(dispatch, "_halo_observes_login", False):
        from firebase_messaging.fcmpushclient import LoginResponse

        @wraps(dispatch)
        async def observe_login(receiver, msg):
            # The SDK's LOGIN counter also includes network errors. Count only
            # explicit negative replies, without retaining the response.
            if isinstance(msg, LoginResponse):
                receiver._halo_login_rejections = (
                    getattr(receiver, "_halo_login_rejections", 0) + 1 if str(msg.error) else 0
                )
            return await dispatch(receiver, msg)

        observe_login._halo_observes_login = True
        FcmPushClient._handle_message = observe_login

    handle._halo_header_compatibility = True
    FcmPushClient._handle_data_message = handle
    return True


def _alert_time(value):
    if isinstance(value, str):
        try:
            created = datetime.fromisoformat(value)
            if created.tzinfo is not None:
                return created.timestamp()
            return created.replace(tzinfo=UTC).timestamp()
        except (OverflowError, ValueError, OSError):
            pass
    return time.time()


def _camera_push(kind, payload, *, legacy):
    from ring_doorbell import RingEvent
    from ring_doorbell.const import DEFAULT_LISTEN_EVENT_EXPIRES_IN

    from halo_gtk.ring_events import _positive_id

    if legacy:
        ding = payload["ding"]
        device_id = _positive_id(ding.get("doorbot_id"))
        name, model = ding.get("device_name"), ding.get("device_kind")
        subtype = payload.get("subtype")
    else:
        device = payload["device"]
        device_id = _positive_id(device.get("id"))
        name, model = device.get("name"), device.get("kind")
        event = payload.get("event")
        ding = event.get("ding") if isinstance(event, dict) else None
        if not isinstance(ding, dict):
            ding = {}
        subtype = ding.get("subtype")
    if device_id is None:
        return None
    # An absent recording ID still permits an alert. A made-up ID would
    # merge unrelated presses or select the wrong recording in Activity.
    return RingEvent(
        id=_positive_id(ding.get("id")),
        doorbot_id=device_id,
        device_name=name if isinstance(name, str) else "Ring device",
        device_kind=model if isinstance(model, str) else "",
        kind=kind,
        state=subtype if isinstance(subtype, str) and subtype else "unknown",
        now=_alert_time(ding.get("created_at")),
        expires_in=DEFAULT_LISTEN_EVENT_EXPIRES_IN,
    )


@checked_adapter(Adapter.PUSH_EVENTS, "ring-doorbell")
def guard_event_parser(listener):
    """Guard both JSON envelopes before the SDK dispatches a notification."""
    from ring_doorbell.const import (
        PUSH_ACTION_INTERCOM_UNLOCK,
        PUSH_NOTIFICATION_INTERCOM,
        PUSH_NOTIFICATION_KINDS,
    )

    from halo_gtk.ring_events import normalized_event_kind

    notify = getattr(listener, "_on_notification", None)
    if getattr(notify, "_halo_guarded", False):
        return True
    if not isinstance(getattr(listener, "_callbacks", None), dict):
        return False
    for name, args in (
        ("_on_notification", ({}, "", None)),
        ("_get_ring_event", ({},)),
        ("_get_legacy_ring_event", ({},)),
        ("_check_is_update", (None,)),
    ):
        method = getattr(listener, name, None)
        if not callable(method) or inspect.iscoroutinefunction(method):
            return False
        try:
            inspect.signature(method).bind(*args)
        except (TypeError, ValueError):
            return False

    next_warning = 0.0

    @wraps(notify)
    def guarded(notification, persistent_id, obj=None):
        nonlocal next_warning
        category = event = None
        try:
            data = notification["data"]
            legacy = "gcmData" in data
            header = json.loads(data["gcmData" if legacy else "android_config"])
            category = header.get("action" if legacy else "category")
            if not isinstance(category, str):
                raise ValueError("Missing push category")
            kind = normalized_event_kind(category)
            if kind in ("ding", "motion") and category.casefold() != PUSH_NOTIFICATION_INTERCOM:
                payload = header if legacy else json.loads(data["data"])
                event = _camera_push(kind, payload, legacy=legacy)
            elif legacy and category == PUSH_ACTION_INTERCOM_UNLOCK and "ding" not in header:
                event = listener._get_legacy_ring_event(header)
            elif not legacy and category in PUSH_NOTIFICATION_KINDS and data.get("data"):
                event = listener._get_ring_event(data)
            if event is not None:
                listener._check_is_update(event)
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
            OSError,
            RecursionError,
        ):
            event = None
        if event is None:
            now = time.monotonic()
            if now >= next_warning:
                next_warning = now + 60
                if not isinstance(category, str) or not re.fullmatch(
                    r"com\.ring\.(?:pn|push)\.[a-zA-Z0-9._-]{1,80}", category
                ):
                    category = "unknown"
                _log.warning("Skipped an unusable Ring push (category=%s)", category)
            return

        # Match the pinned receiver's update and subscription order, without
        # logging the envelope or treating callback failures as bad input.
        for callback in listener._callbacks.values():
            callback(event)

    guarded._halo_guarded = True
    listener._on_notification = guarded
    return True
