from __future__ import annotations

import pytest

from halo_gtk import power_status


class _Device:
    name = "Camera"
    family = "stickup_cams"

    def __init__(self, battery_life=None, attrs=None, battery_capable=True):
        self.battery_life = battery_life
        self._attrs = attrs if attrs is not None else {}
        self._battery_capable = battery_capable

    def has_capability(self, capability):
        if str(capability).lower().endswith("battery") or str(capability).lower() == "battery":
            return self._battery_capable
        return False


class _BrokenDevice:
    @property
    def battery_life(self):
        raise RuntimeError("unavailable")

    @property
    def _attrs(self):
        raise RuntimeError("unavailable")


def test_camera_power_status_preserves_uncertainty_when_battery_health_is_missing():
    status = power_status.camera_power_status(_Device())

    assert status.icon_name == "battery-missing-symbolic"
    assert status.tooltip == "Battery: Unknown"


def test_camera_power_status_uses_unknown_icon_when_metadata_is_unavailable():
    status = power_status.camera_power_status(_BrokenDevice())

    assert status.icon_name == "dialog-question-symbolic"
    assert status.tooltip == "Unknown / Error"


def test_camera_power_status_uses_expected_battery_ranges():
    expected = {
        100: "battery-level-100-symbolic",
        76: "battery-level-100-symbolic",
        75: "battery-level-60-symbolic",
        51: "battery-level-60-symbolic",
        50: "battery-level-40-symbolic",
        26: "battery-level-40-symbolic",
        25: "battery-level-20-symbolic",
        6: "battery-level-20-symbolic",
        5: "battery-level-0-symbolic",
        0: "battery-level-0-symbolic",
    }

    for percent, icon_name in expected.items():
        status = power_status.camera_power_status(_Device(percent))
        assert status.icon_name == icon_name
        assert status.tooltip == f"Battery: {percent}%"


def test_camera_power_status_prioritizes_external_power_over_battery_field():
    status = power_status.camera_power_status(
        _Device(
            0,
            attrs={
                "external_connection": True,
                "settings": {"power_mode": "wired"},
            },
        )
    )

    assert status.icon_name == "ac-adapter-symbolic"
    assert status.tooltip == "Plugged-In / Hardwired"


def test_camera_power_status_uses_charging_battery_icon_when_reported():
    status = power_status.camera_power_status(
        _Device(
            63,
            attrs={
                "external_connection": True,
                "battery_present": True,
                "battery_charging": True,
            },
        )
    )

    assert status.icon_name == "battery-level-60-charging-symbolic"
    assert status.tooltip == "Battery charging: 63%"


def test_camera_power_status_uses_available_icon_for_high_charging_battery():
    status = power_status.camera_power_status(
        _Device(
            100,
            attrs={
                "external_connection": True,
                "battery_present": True,
                "battery_charging": True,
            },
        )
    )

    assert status.icon_name == "battery-level-90-charging-symbolic"
    assert status.tooltip == "Battery charging: 100%"


def test_camera_power_status_uses_battery_unknown_icon_when_battery_has_no_percent():
    status = power_status.camera_power_status(_Device(attrs={"battery_present": True}))

    assert status.icon_name == "battery-missing-symbolic"
    assert status.tooltip == "Battery: Unknown"


def test_camera_power_status_treats_external_power_without_battery_as_hardwired():
    status = power_status.camera_power_status(
        _Device(
            attrs={
                "external_connection": True,
                "battery_present": False,
            },
        )
    )

    assert status.icon_name == "ac-adapter-symbolic"
    assert status.tooltip == "Plugged-In / Hardwired"


@pytest.mark.parametrize("percent", [15, 100, None])
def test_camera_power_status_does_not_infer_hardwiring_from_capability(percent):
    status = power_status.camera_power_status(_Device(percent, battery_capable=False))
    assert status.tooltip == (f"Battery: {percent}%" if percent is not None else "Unknown / Error")


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_battery_values_do_not_break_camera_cards(value):
    status = power_status.camera_power_status(_Device(value, attrs={"battery_present": True}))

    assert status.tooltip == "Battery: Unknown"


def test_external_power_does_not_imply_battery_charging():
    for health in ({}, {"battery_charging": False}):
        status = power_status.camera_power_status(
            _Device(
                63, attrs={"external_connection": True, "battery_present": True, "health": health}
            )
        )
        assert status.tooltip == "Plugged in, 63%"
        assert status.icon_name == "battery-level-60-symbolic"
