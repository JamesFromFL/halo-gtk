"""Camera network status helpers."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from math import isfinite
from typing import Any


@dataclass(frozen=True)
class NetworkStatus:
    icon_name: str
    tooltip: str


def camera_network_status(device: Any) -> NetworkStatus:
    """Return the network icon and tooltip for a Ring camera device."""
    attrs = _all_metadata(device)
    status = _find_value(attrs, "connection_status")
    connected = status is True or str(status).casefold() in {"online", "connected"}
    offline = status is False or str(status).casefold() in {
        "offline",
        "disconnected",
        "unreachable",
    }
    if _find_value(attrs, "stale") is True:
        return NetworkStatus("network-wireless-symbolic", "Last report out of date")
    if offline:
        return NetworkStatus("network-offline-symbolic", "Disconnected")
    state = "Online" if connected else "Connection unknown"
    if _connection_kind(attrs) == "ethernet":
        return NetworkStatus("network-wired-symbolic", f"Ethernet · {state}")
    signal = _signal(attrs)
    if signal is None:
        return NetworkStatus("network-wireless-symbolic", f"{state} · Signal unknown")
    level, reading = signal
    return NetworkStatus(_wireless_icon_name(level), f"{state} · Wi-Fi {reading}")


def _connection_kind(attrs: dict) -> str:
    for key in (
        "connection_type",
        "network_connection_type",
        "network_type",
        "connection",
        "medium",
    ):
        value = _find_value(attrs, key)
        if value is None:
            continue
        text = str(value).lower()
        if any(token in text for token in ("wifi", "wi-fi", "wireless", "wlan")):
            return "wifi"
        if any(token in text for token in ("ethernet", "wired", "lan")):
            return "ethernet"
    return "wifi"


def _signal(attrs: dict) -> tuple[int, str] | None:
    """Use a derived strength only to choose the icon. Quote the original reading."""
    for key in ("rssi", "wifi_rssi", "latest_rssi", "latest_wifi_rssi", "latest_signal_strength"):
        for value in _values(attrs, key):
            number = _number_from_value(value)
            if number is not None and -150 <= number < 0:
                return max(0, min(100, round(2 * (number + 100)))), f"{number:g} dBm"
    for key in (
        "wifi_signal_percentage",
        "wifi_signal_percent",
        "signal_percentage",
        "signal_percent",
        "connection_percentage",
        "connection_percent",
        "latest_signal_strength_percentage",
        "rssi_percentage",
        "rssi_percent",
        "wifi_rssi_percentage",
        "wifi_rssi_percent",
    ):
        for value in _values(attrs, key):
            number = _number_from_value(value)
            if number is not None and 0 <= number <= 100:
                return round(number), f"{number:g}%"
    category = _category_value(attrs)
    if category:
        level = _category_level(category)
        if level is not None:
            return level, category.replace("_", " ").capitalize()
    return None


def _wireless_icon_name(percent: int) -> str:
    if percent <= 24:
        return "network-wireless-signal-none-symbolic"
    if percent <= 49:
        return "network-wireless-signal-weak-symbolic"
    if percent <= 69:
        return "network-wireless-signal-ok-symbolic"
    if percent <= 84:
        return "network-wireless-signal-good-symbolic"
    return "network-wireless-signal-excellent-symbolic"


def _category_level(value: str) -> int | None:
    return {
        "poor": 10,
        "bad": 30,
        "weak": 30,
        "low": 30,
        "very weak": 10,
        "moderate": 50,
        "fair": 50,
        "ok": 50,
        "okay": 50,
        "good": 70,
        "excellent": 90,
        "strong": 90,
    }.get(value.casefold().replace("_", " ").replace("-", " "))


def _category_value(value: Any) -> str | None:
    for key in (
        "rssi_category",
        "wifi_signal_category",
        "signal_category",
        "connection_category",
    ):
        for found in _values(value, key):
            if isinstance(found, str) and _category_level(found) is not None:
                return found
    return None


def _number_from_value(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = (
            float(value)
            if isinstance(value, int | float)
            else float(str(value).strip().rstrip("%"))
        )
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _all_metadata(device: Any) -> dict[str, Any]:
    attrs = _safe_dict_attr(device, "_attrs")
    health_attrs = _safe_dict_attr(device, "_health_attrs")
    metadata = dict(attrs)
    if health_attrs:
        metadata["_health_attrs"] = health_attrs
    for attr in ("connection_status", "family", "kind", "model"):
        with suppress(Exception):
            if (value := getattr(device, attr)) is not None:
                metadata[attr] = value
    return metadata


def _safe_dict_attr(device: Any, attr_name: str) -> dict[str, Any]:
    try:
        value = getattr(device, attr_name, {})
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _values(attrs: dict, key: str):
    # Ignore other devices embedded in this camera's metadata.
    health = attrs.get("_health_attrs")
    for source in (
        attrs,
        attrs.get("health"),
        health,
        health.get("device_health") if isinstance(health, dict) else None,
    ):
        if isinstance(source, dict):
            value = source.get(key)
            if value is not None and (not isinstance(value, str) or value.strip()):
                yield value


def _find_value(attrs: dict, key: str) -> Any:
    return next(_values(attrs, key), None)
