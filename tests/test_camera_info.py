from __future__ import annotations

from halo_gtk import camera_info


class _Device:
    id = 123
    device_api_id = "abc"
    name = "Front Door"
    family = "doorbots"
    kind = "lpd_v4"
    model = "Doorbell"
    connection_status = "online"
    battery_life = 100
    has_subscription = True
    subscribed = True
    subscribed_motions = True
    motion_detection = True
    light = None
    lights = None
    volume = 6
    existing_doorbell_type = None
    existing_doorbell_type_enabled = False
    _attrs = {
        "settings": {"power_mode": "wired"},
        "health": {"wifi_name": "ExampleWiFi", "auth_token": "secret"},
    }
    _health_attrs = {
        "rssi_category": "good",
        "latest_signal_strength": 77,
        "address": "private",
    }

    def has_capability(self, _capability):
        return False


def test_camera_info_sections_include_overview_and_health_details():
    sections = camera_info.camera_info_sections(_Device())
    titles = [section["title"] for section in sections]

    assert "Overview" in titles
    assert "Health Details" in titles

    overview = next(section for section in sections if section["title"] == "Overview")
    assert ("Power", "Plugged-In / Hardwired") in overview["rows"]
    assert ("Connection", "Online · Wi-Fi Good") in overview["rows"]


def test_camera_info_sections_redact_sensitive_metadata():
    sections = camera_info.camera_info_sections(_Device())
    health_rows = dict(
        next(section for section in sections if section["title"] == "Health Details")["rows"]
    )
    metadata_rows = dict(
        next(section for section in sections if section["title"] == "Device Metadata")["rows"]
    )

    assert health_rows["address"] == "<redacted>"
    assert metadata_rows["health.auth_token"] == "<redacted>"


def test_device_info_filters_network_and_account_identifiers():
    keys = (
        "accountEmail",
        "wifiName",
        "wifi_name",
        "networkSSID",
        "macAddress",
        "wifiMac",
        "bssid",
        "deviceMACAddress",
        "ipAddress",
        "e_mail",
        "wifiPassword",
        "accessToken",
    )
    values = camera_info._flatten_mapping({"health": dict.fromkeys(keys, "private")})
    assert values and all(value == "<redacted>" for _, value in values)
    assert camera_info._sanitize(80, "latestSignalStrength") == 80


def test_device_info_redacts_people_and_device_identifiers_without_hiding_signal():
    device = _Device()
    device._attrs = {
        "owner": {"firstName": "private", "last_name": "private"},
        "shared_users": [{"phone": "private"}, {"phoneNumber": "private"}],
        "zip_code": 12345,
        "serialNumber": "private",
        "settings": {"wifi": {"network": "private", "rssi": -65}},
    }
    device._health_attrs = {"serial_number": "private", "zip": "private"}
    sections = {
        section["title"]: dict(section["rows"])
        for section in camera_info.camera_info_sections(device)
    }
    metadata = sections["Device Metadata"]
    assert metadata.pop("settings.wifi.rssi") == -65
    assert set(metadata.values()) == {"<redacted>"}
    assert set(sections["Health Details"].values()) == {"<redacted>"}
    assert camera_info._sanitize(-65, "wifi.network.rssi") == -65
    assert camera_info._sanitize("Camera", "deviceName") == "Camera"


def test_device_info_health_errors_use_safe_markup():
    from types import SimpleNamespace

    shown = []
    content = SimpleNamespace(
        get_root=lambda: True,
        refresh=lambda: None,
        _status_row=SimpleNamespace(set_subtitle=shown.append),
    )
    camera_info.CameraInfoContent._finish_health_refresh(content, "<Unavailable> & retry")
    assert shown == ["&lt;Unavailable&gt; &amp; retry"]


def test_mac_as_device_identifier_and_failed_refresh_are_private(monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    device = _Device()
    device.device_api_id = "00:11:22:33:44:55"
    device._attrs = {"device_id": "001122334455"}
    device.async_update_health_data = lambda: None

    def fail(_):
        raise RuntimeError("private raw response")

    monkeypatch.setattr(camera_info, "get_client", lambda: SimpleNamespace(submit=fail))
    with caplog.at_level(logging.DEBUG):
        message = camera_info._refresh_device_health(device)
    assert "private" not in caplog.text + message
    assert "00:11" not in str(camera_info.camera_info_sections(device))
    assert "00112233" not in str(camera_info.camera_info_sections(device))
