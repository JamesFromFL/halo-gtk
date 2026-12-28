"""Offline push startup classifications against the locked SDK."""

import socket
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from firebase_messaging.fcmregister import FcmRegister
from ring_doorbell import RingEventListener

from halo_gtk.push_diagnostics import startup_failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed_step", "expected"),
    [
        ("gcm_check_in", "Google check-in"),
        ("gcm_register", "Google registration"),
        ("fcm_install", "Firebase installation"),
    ],
)
async def test_pinned_registration_errors(monkeypatch, failed_step, expected):
    # Exercise the SDK's actual exception paths. No session, keys or network.
    monkeypatch.setattr(FcmRegister, "generate_keys", lambda self: {})
    for step in ("gcm_check_in", "gcm_register", "fcm_install"):
        result = None if step == failed_step else {"fixture": True}
        monkeypatch.setattr(FcmRegister, step, AsyncMock(return_value=result))
    auth = SimpleNamespace(get_device_model=lambda: "test", _session=object())
    listener = RingEventListener(SimpleNamespace(auth=auth))
    with pytest.raises(RuntimeError) as raised:
        await listener.start()
    assert startup_failure(raised.value) == expected


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (socket.gaierror("private"), "DNS"),
        (ssl.SSLError("private"), "TLS"),
        (TimeoutError("private"), "timeout"),
        (aiohttp.ClientConnectionError("private"), "network"),
        (aiohttp.ClientResponseError(None, (), status=503, message="private"), "HTTP 503"),
        (aiohttp.ClientResponseError(None, (), status=999, message="private"), "unknown"),
        (aiohttp.ClientResponseError(None, (), status="private"), "unknown"),
        (RuntimeError("Unable to register with fcm: private"), "unknown"),
        (RuntimeError("Unable to register with fcm", "private"), "unknown"),
        (RuntimeError({"private": "data"}), "unknown"),
    ],
)
def test_failure_never_includes_untrusted_error_text(error, category):
    assert startup_failure(error) == category
    wrapper = Exception("private")
    wrapper.__cause__ = error
    assert startup_failure(wrapper) == category
