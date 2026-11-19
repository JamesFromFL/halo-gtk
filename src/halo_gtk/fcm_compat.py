"""Web Push header compatibility for the locked firebase-messaging receiver."""

from __future__ import annotations

import base64
import logging
from importlib.metadata import version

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


def install_fcm_header_compatibility() -> None:
    # https://github.com/sdb9696/firebase-messaging/pull/46
    # Keep the SDK's authenticated payload decryption and message acknowledgment.
    if version("firebase-messaging") != "0.4.5":
        return

    from cryptography.exceptions import InvalidTag
    from firebase_messaging import FcmPushClient
    from http_ece import ECEException

    handle_data_message = FcmPushClient._handle_data_message
    if getattr(handle_data_message, "_halo_header_compatibility", False):
        return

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

    handle._halo_header_compatibility = True
    FcmPushClient._handle_data_message = handle
