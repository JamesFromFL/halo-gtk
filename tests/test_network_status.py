from __future__ import annotations

import pytest

from halo_gtk import network_status


class _Device:
    name = "Camera"
    family = "stickup_cams"
    connection_status = "online"

    def __init__(self, attrs=None, health_attrs=None):
        self._attrs = attrs if attrs is not None else {}
        self._health_attrs = health_attrs if health_attrs is not None else {}


def test_camera_network_status_uses_percent_ranges():
    expected = {
        0: ("network-wireless-signal-none-symbolic", "Online · Wi-Fi 0%"),
        1: ("network-wireless-signal-none-symbolic", "Online · Wi-Fi 1%"),
        24: ("network-wireless-signal-none-symbolic", "Online · Wi-Fi 24%"),
        25: ("network-wireless-signal-weak-symbolic", "Online · Wi-Fi 25%"),
        49: ("network-wireless-signal-weak-symbolic", "Online · Wi-Fi 49%"),
        50: ("network-wireless-signal-ok-symbolic", "Online · Wi-Fi 50%"),
        69: ("network-wireless-signal-ok-symbolic", "Online · Wi-Fi 69%"),
        70: ("network-wireless-signal-good-symbolic", "Online · Wi-Fi 70%"),
        84: ("network-wireless-signal-good-symbolic", "Online · Wi-Fi 84%"),
        85: ("network-wireless-signal-excellent-symbolic", "Online · Wi-Fi 85%"),
        100: ("network-wireless-signal-excellent-symbolic", "Online · Wi-Fi 100%"),
    }

    for percent, (icon_name, tooltip) in expected.items():
        status = network_status.camera_network_status(_Device({"wifi_signal_percentage": percent}))
        assert status.icon_name == icon_name
        assert status.tooltip == tooltip


def test_camera_network_status_shows_original_rssi():
    status = network_status.camera_network_status(_Device({"rssi": -67}))

    assert status.icon_name == "network-wireless-signal-ok-symbolic"
    assert status.tooltip == "Online · Wi-Fi -67 dBm"


def test_camera_network_status_uses_category_when_percent_is_missing():
    status = network_status.camera_network_status(_Device({"rssi_category": "good"}))

    assert status.icon_name == "network-wireless-signal-good-symbolic"
    assert status.tooltip == "Online · Wi-Fi Good"


def test_camera_network_status_uses_ethernet_icon_for_wired_connection():
    status = network_status.camera_network_status(
        _Device({"connection_type": "ethernet", "signal_percentage": 100})
    )

    assert status.icon_name == "network-wired-symbolic"
    assert status.tooltip == "Ethernet · Online"


@pytest.mark.parametrize("connection", ["wlan", "wireless LAN", "Wi-Fi"])
def test_wireless_lan_is_not_classified_as_ethernet(connection):
    status = network_status.camera_network_status(
        _Device({"connection_type": connection, "signal_percentage": 100})
    )

    assert status.icon_name == "network-wireless-signal-excellent-symbolic"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "-inf", "nan", 10**1000])
def test_invalid_signal_values_fall_back_to_valid_health_data(value):
    status = network_status.camera_network_status(
        _Device({"signal_percentage": value, "rssi": -67})
    )

    assert status.tooltip == "Online · Wi-Fi -67 dBm"


def test_missing_signal_does_not_claim_an_online_camera_is_disconnected():
    status = network_status.camera_network_status(_Device())

    assert status.tooltip == "Online · Signal unknown"
    assert status.icon_name == "network-wireless-symbolic"


def test_offline_status_overrides_cached_signal_strength():
    device = _Device({"connection_type": "ethernet", "signal_percentage": 100})
    device.connection_status = "offline"

    status = network_status.camera_network_status(device)

    assert status.tooltip == "Disconnected"
    assert status.icon_name == "network-offline-symbolic"


def test_weak_and_stale_reports_do_not_claim_disconnect():
    device = _Device({"rssi": -105})
    assert network_status.camera_network_status(device).tooltip == "Online · Wi-Fi -105 dBm"
    device._attrs["stale"] = True
    assert network_status.camera_network_status(device).tooltip == "Last report out of date"


@pytest.mark.parametrize("blank", [None, "", "  ", "unknown"])
def test_empty_signal_does_not_hide_valid_device_health(blank):
    device = _Device({"rssi": blank, "other_devices": [{"rssi": -20}]}, {"rssi": -73})
    assert network_status.camera_network_status(device).tooltip == "Online · Wi-Fi -73 dBm"


def test_signal_only_uses_camera_health_paths():
    device = _Device({"linked": {"rssi": -20}, "health": {"rssi": -70}})
    assert network_status.camera_network_status(device).tooltip == "Online · Wi-Fi -70 dBm"
