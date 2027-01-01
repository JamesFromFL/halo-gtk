"""Tests for the sanitized Ring power-inspection script."""

from __future__ import annotations

from scripts import inspect_ring_power


def test_public_properties_redact_sensitive_allowlisted_keys():
    class Device:
        address = "private address"
        name = "Front Door"

    properties = inspect_ring_power._public_properties(Device(), power_only=False)

    assert properties["address"] == "<redacted>"
    assert properties["name"] == "<redacted>"


def test_long_urls_are_filtered_before_shortening():
    assert inspect_ring_power._sanitize("https://example.test/" + "x" * 420) == "<redacted-url>"


def test_diagnostics_print_only_known_metadata_and_safe_values(capsys):
    from types import SimpleNamespace

    from scripts import inspect_ring_history

    private = "private@example.invalid"
    raw = {
        "email": private,
        "power_phone": "+15550190000",
        "battery_life": "15",
        "unknown_person": "private face",
        "cv_properties": {"detection_type": "human", "labels": ["private face"]},
        "battery": {"address": private, "level": "aa:bb:cc:dd:ee:ff"},
        "motion_source": private,
        "kind": "ding",
        "family": private,
        "charging": private,
    }
    device = SimpleNamespace(
        _attrs=raw, model=private, family=private, kind=private, battery_life=15
    )
    for only in (False, True):
        payload = inspect_ring_power._device_payload(device, power_only=only)
        assert "15" in str(payload)
        for secret in (private, "+15550190000", "private face", "aa:bb:cc:dd:ee:ff"):
            assert secret not in str(payload)
    inspect_ring_history._print_event(1, raw, deep=True)
    output = capsys.readouterr().out
    assert "human" in output and "ding" in output
    for secret in (private, "+15550190000", "private face", "aa:bb:cc:dd:ee:ff"):
        assert secret not in output
