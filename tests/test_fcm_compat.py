"""Exercise the pinned receiver with encrypted fixture data and no connections."""

import base64
from unittest.mock import AsyncMock

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from firebase_messaging import FcmPushClient, FcmRegisterConfig
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza

from halo_gtk.fcm_compat import install_fcm_header_compatibility


def _encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _public_bytes(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


@pytest.mark.asyncio
async def test_web_push_with_unpadded_headers_and_unreadable_message(monkeypatch):
    # Restore the SDK's original method after the version-scoped patch.
    monkeypatch.setattr(FcmPushClient, "_handle_data_message", FcmPushClient._handle_data_message)
    install_fcm_header_compatibility()
    recipient = ec.generate_private_key(ec.SECP256R1())
    sender = ec.generate_private_key(ec.SECP256R1())
    secret = b"\x11" * 16
    salt = b"\x22" * 16
    keys = {
        "private": _encode(
            recipient.private_bytes(
                serialization.Encoding.DER,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        ),
        "secret": _encode(secret),
    }
    payload = http_ece.encrypt(
        b'{"kind":"fixture"}',
        salt=salt,
        private_key=sender,
        dh=_public_bytes(recipient),
        auth_secret=secret,
        version="aesgcm",
    )
    received = []
    receiver = FcmPushClient(
        lambda event, _id, _context: received.append(event),
        FcmRegisterConfig("fixture", "fixture", "fixture", "fixture"),
        {"keys": keys, "gcm": {"app_id": "fixture"}},
    )
    receiver._send_selective_ack = AsyncMock()

    def message(identifier, data):
        stanza = DataMessageStanza(persistent_id=identifier, raw_data=data)
        stanza.app_data.add(
            key="crypto-key", value=f'p256ecdsa=fixture; dh="{_encode(_public_bytes(sender))}"'
        )
        stanza.app_data.add(key="encryption", value=f"rs=4096,salt={_encode(salt)}")
        stanza.app_data.add(key="subtype", value="fixture")
        return stanza

    unreadable = message("unreadable", b"invalid ciphertext")
    valid = message("valid", payload)
    original_headers = [(field.key, field.value) for field in valid.app_data]
    await receiver._handle_message(unreadable)
    await receiver._handle_message(valid)

    assert received == [{"kind": "fixture"}]
    assert receiver.persistent_ids == ["unreadable", "valid"]
    assert [call.args[0] for call in receiver._send_selective_ack.await_args_list] == [
        "unreadable",
        "valid",
    ]
    assert [(field.key, field.value) for field in valid.app_data] == original_headers
