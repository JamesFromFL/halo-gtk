"""Web Push header compatibility for the locked firebase-messaging receiver."""

from __future__ import annotations

import base64
import inspect
import logging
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


@checked_adapter(Adapter.PUSH_EVENTS, "ring-doorbell")
def guard_event_parser(listener):
    """Isolate unrecognised payloads without swallowing application callback errors."""
    parse = getattr(listener, "_get_ring_event", None)
    if not callable(parse) or inspect.iscoroutinefunction(parse):
        return False
    if getattr(parse, "_halo_guarded", False):
        return True
    inspect.signature(parse).bind({})

    @wraps(parse)
    def guarded(data):
        if not isinstance(data, dict):
            return None
        try:
            return parse(data)
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
            OSError,
        ):
            _log.debug("Skipped a push message without a usable camera event")
            return None

    guarded._halo_guarded = True
    listener._get_ring_event = guarded
    return True
