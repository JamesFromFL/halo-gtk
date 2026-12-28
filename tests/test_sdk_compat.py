"""Exercise the installed SDK boundaries without a session, network or GTK."""

import tomllib
from importlib import metadata
from pathlib import Path

import pytest
from firebase_messaging import FcmPushClient
from ring_doorbell import Auth, Ring

from halo_gtk import sdk_compat as sdk
from halo_gtk.fcm_compat import install_fcm_header_compatibility


@pytest.fixture(autouse=True)
def isolate_health(monkeypatch):
    monkeypatch.setattr(sdk, "_health", {})
    monkeypatch.setattr(FcmPushClient, "_handle_data_message", FcmPushClient._handle_data_message)


def test_validated_versions_match_installed_lock():
    with (Path(__file__).resolve().parents[1] / "uv.lock").open("rb") as source:
        lock = {item["name"]: item["version"] for item in tomllib.load(source)["package"]}
    for name, version in sdk.VALIDATED.items():
        assert lock[name] == metadata.version(name) == version


def test_locked_sdk_installs_per_instance_without_rewrapping():
    auth = Auth("fixture")
    ring = Ring(auth)
    assert set(sdk.adapter_health().values()) == {"not attempted"}
    for attempt in range(2):
        assert sdk.install_serialized_auth_refresh(auth)
        assert sdk.install_device_inventory_refresh(ring)
        assert install_fcm_header_compatibility()
        installed = (
            auth.async_refresh_tokens,
            auth.async_query,
            ring.async_update_devices,
            FcmPushClient._handle_data_message,
        )
        if not attempt:
            first = installed
        else:
            assert all(a is b for a, b in zip(first, installed, strict=True))
    for adapter in (sdk.Adapter.AUTH, sdk.Adapter.INVENTORY, sdk.Adapter.PUSH):
        assert sdk.adapter_health()[adapter] == "loaded"
    assert not hasattr(Auth("other"), "_halo_refresh_serialized")
    assert not hasattr(Ring(auth), "_halo_inventory_refresh_installed")


def test_changed_calls_are_rejected_before_writing(monkeypatch):
    auth = Auth("fixture")
    ring = Ring(auth)

    async def incompatible(extra, missing):
        raise AssertionError("Never call the SDK in a contract check")

    monkeypatch.setattr(auth, "async_query", incompatible)
    monkeypatch.setattr(ring, "async_update_devices", incompatible)
    monkeypatch.setattr(FcmPushClient, "_handle_data_message", incompatible)
    assert not sdk.install_serialized_auth_refresh(auth)
    assert not sdk.install_device_inventory_refresh(ring)
    assert not install_fcm_header_compatibility()
    assert auth.async_refresh_tokens.__func__ is Auth.async_refresh_tokens
    assert ring.async_update_devices is FcmPushClient._handle_data_message is incompatible
    for adapter in (sdk.Adapter.AUTH, sdk.Adapter.INVENTORY, sdk.Adapter.PUSH):
        assert sdk.adapter_health()[adapter] == "contract mismatch"


@pytest.mark.parametrize("missing", [False, True])
def test_unavailable_or_newer_release_never_modifies_sdk(monkeypatch, missing, caplog):
    def candidate(_distribution):
        if missing:
            raise metadata.PackageNotFoundError("sensitive-fixture")
        return "99.9.0+sensitive-fixture"

    monkeypatch.setattr(metadata, "version", candidate)
    original = FcmPushClient._handle_data_message
    assert not install_fcm_header_compatibility()
    assert FcmPushClient._handle_data_message is original
    assert sdk.adapter_health()[sdk.Adapter.PUSH] == (
        "unavailable" if missing else "unsupported version"
    )
    assert "sensitive-fixture" not in caplog.text + str(sdk.adapter_health())
