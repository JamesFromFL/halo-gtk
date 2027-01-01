"""Exercise the pinned receiver with encrypted fixture data and no connections."""

import base64
import json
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


@pytest.mark.asyncio
async def test_receiver_distinguishes_negative_login_replies_and_resets_on_success(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from firebase_messaging.proto.mcs_pb2 import LoginResponse

    monkeypatch.setattr(FcmPushClient, "_handle_message", FcmPushClient._handle_message)
    monkeypatch.setattr(FcmPushClient, "_handle_data_message", FcmPushClient._handle_data_message)
    assert install_fcm_header_compatibility()
    receiver = SimpleNamespace(
        input_stream_id=0,
        _try_increment_error_count=Mock(return_value=False),
        _reset_error_count=Mock(),
    )
    refused = LoginResponse()
    refused.error.code = 1
    for count in (1, 2):
        await FcmPushClient._handle_message(receiver, refused)
        assert receiver._halo_login_rejections == count
    await FcmPushClient._handle_message(receiver, LoginResponse())
    assert receiver._halo_login_rejections == 0


@pytest.fixture
def push_receiver():
    from types import SimpleNamespace

    from ring_doorbell import RingEventListener

    from halo_gtk.fcm_compat import guard_event_parser

    ring = SimpleNamespace(auth=SimpleNamespace(get_device_model=lambda: "fixture"))
    listener = RingEventListener(ring)
    assert guard_event_parser(listener)
    assert guard_event_parser(listener)
    received = []
    listener.add_notification_callback(received.append)
    return listener, received


def _push(category, ding, *, legacy=False, device_id=42):
    device = {"id": device_id, "name": "Fixture", "kind": "doorbell"}
    if legacy:
        payload = {
            "action": category,
            "ding": {"doorbot_id": device_id, "device_name": "Fixture", **ding},
        }
        if "subtype" in ding:
            payload["subtype"] = ding["subtype"]
        return {"data": {"gcmData": json.dumps(payload)}}
    return {
        "data": {
            "android_config": json.dumps({"category": category}),
            "data": json.dumps({"device": device, "event": {"ding": ding} if ding else {}}),
        }
    }


@pytest.mark.parametrize(
    "category, legacy, kind",
    [
        ("com.ring.pn.live-event.ding", False, "ding"),
        ("com.ring.pn.live-event.motion", False, "motion"),
        ("com.ring.push.HANDLE_NEW_DING", True, "ding"),
        ("com.ring.push.HANDLE_NEW_MOTION", True, "motion"),
    ],
)
@pytest.mark.parametrize("missing", ["subtype", "created_at", "id", "all"])
def test_camera_push_uses_available_fields_and_never_invents_an_id(
    push_receiver, category, legacy, kind, missing, caplog
):
    import time

    listener, received = push_receiver
    ding = {"id": "5", "created_at": "2025-01-01T00:00:00Z", "subtype": "active"}
    if missing == "all":
        ding.clear()
    else:
        ding.pop(missing)
    start = time.time()
    listener._on_notification(_push(category, ding, legacy=legacy, device_id="42"), "fixture")
    [event] = received
    assert (event.kind, event.doorbot_id, event.device_name) == (kind, 42, "Fixture")
    assert event.id == (5 if "id" in ding else None)
    assert event.state == ding.get("subtype", "unknown")
    if "created_at" in ding:
        assert event.now == 1735689600
    else:
        assert start <= event.now <= time.time()
    assert not caplog.records


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"data": None},
        {"data": {"gcmData": "{"}},
        {"data": {"gcmData": '{"ding":{"doorbot_id":42}}'}},
        {"data": {"gcmData": '{"action":"com.ring.push.HANDLE_NEW_DING","ding":{}}'}},
        {"data": {"android_config": "[]", "data": "{}"}},
        {"data": {"android_config": '{"category":"com.ring.pn.live-event.ding"}', "data": "{"}},
        _push({"kind": "ding"}, {"id": 9}),
        _push("com.ring.pn.live-event.ding", {"id": 9}, device_id=True),
        _push("com.ring.pn.live-event.motion", {"id": 9}, device_id=0),
        _push("com.ring.pn.live-event.ding", {"id": 9}, device_id=["private"]),
        _push(
            "com.ring.pn.unrecognized",
            {"id": 9, "created_at": "2025-01-01T00:00:00Z", "subtype": "active"},
        ),
    ],
)
def test_bad_envelopes_warn_once_then_deliver_the_next_push(push_receiver, bad, caplog):
    listener, received = push_receiver
    for _ in range(3):
        listener._on_notification(bad, "private")
    assert not received
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "WARNING"
    assert "private" not in caplog.text
    listener._on_notification(_push("com.ring.pn.live-event.ding", {"id": 8}), "private")
    assert [event.id for event in received] == [8]


def test_receiver_warning_limits_and_filters_categories(push_receiver, monkeypatch, caplog):
    import logging
    import time

    listener, _ = push_receiver
    tick = 100
    monkeypatch.setattr(time, "monotonic", lambda: tick)
    caplog.set_level(logging.DEBUG)
    for category in ("com.ring.pn.live-event.motion", "private\nbody", "com.ring.pn.future"):
        bad = _push(category, {"id": "private"}, device_id="private")
        listener._on_notification(bad, "private")
        listener._on_notification(bad, "private")
        tick += 61
    assert [r.args for r in caplog.records] == [
        ("com.ring.pn.live-event.motion",),
        ("unknown",),
        ("com.ring.pn.future",),
    ]
    assert "private" not in caplog.text and "Fixture" not in caplog.text


def test_push_guard_preserves_update_detection_and_callback_exceptions(push_receiver):
    listener, received = push_receiver
    payload = _push("com.ring.pn.live-event.ding", {"id": 8, "created_at": "2090-01-01T00:00:00Z"})
    listener._on_notification(payload, "one")
    listener._on_notification(payload, "two")
    assert [event.is_update for event in received] == [False, True]

    def callback(_event):
        raise ValueError("callback failed")

    listener.add_notification_callback(callback)
    with pytest.raises(ValueError, match="callback failed"):
        listener._on_notification(payload, "three")


def test_push_guard_preserves_intercom_parsing_without_inventing_a_call(push_receiver):
    from types import SimpleNamespace

    listener, received = push_receiver
    listener._ring.get_device_by_api_id = lambda _id: SimpleNamespace(
        name="fixture", kind="intercom_handset_video"
    )
    listener._on_notification(_push("com.ring.pn.live-event.intercom", {}), "missing")
    assert not received
    listener._on_notification(
        {
            "data": {
                "gcmData": json.dumps(
                    {
                        "action": "com.ring.push.INTERCOM_UNLOCK_FROM_APP",
                        "alarm_meta": {"device_zid": 42},
                    }
                )
            }
        },
        "notice",
    )
    [observation] = received
    assert observation.kind == "intercom_unlock"
    assert observation.doorbot_id == 42
