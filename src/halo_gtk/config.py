"""Application configuration stored under the user's XDG config directory."""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from halo_gtk import APP_ID, profile, storage_paths
from halo_gtk.atomic_io import atomic_write_json
from halo_gtk.notification_rules import normalize as normalize_notification_rules

_log = logging.getLogger(__name__)

CONFIG_DIR = storage_paths.config_dir()
CONFIG_FILE = CONFIG_DIR / "settings.json"
LEGACY_CONFIG_FILE = CONFIG_DIR / "config.json"

_DEFAULTS: dict[str, Any] = {
    "appearance": "system",
    "show_notifications": True,
    "notify_doorbell": True,
    "notify_motion": True,
    "notify_alarm": True,
    "notify_alarm_mode": False,
    "notify_alarm_sensor": False,
    "notify_alarm_health": False,
    "notify_alarm_connection": True,
    "alarm_notification_details": False,
    "notification_preview_images": True,
    "notification_summaries": True,
    "notification_rules": {},
    "custom_notification_messages": False,
    "custom_doorbell_message": "",
    "custom_motion_message": "",
    "custom_alarm_message": "",
    "camera_grid_size": "medium",
    "camera_grid_density_preset": "balanced",
    "camera_order": [],
    "live_monitoring_grid_size": "medium",
    "live_monitoring_camera_order": [],
    # None means use the old preference or defaults. An empty list is an explicit selection.
    "live_monitoring_camera_ids": None,
    "live_monitoring_hidden_camera_ids": [],
    "live_monitoring_autostart": False,
    "live_monitoring_continue_on_page_exit": False,
    "live_monitoring_keep_streams_in_focus": False,
    "live_monitoring_allow_six_streams": False,
    "live_monitoring_unmute_on_start": False,
    "event_history_next_auto_play": False,
    "background_service": False,
    "autostart_login": False,
    "autostart_background": False,
    "show_tray_icon": True,
    "snapshot_dir": str(Path.home() / "Pictures" / "halo-gtk"),
    "video_dir": str(Path.home() / "Videos" / "halo-gtk"),
    "create_camera_subfolders": False,
    "open_folder_after_save": False,
}

_KEYS: dict[str, tuple[str, str]] = {
    "show_notifications": ("show-notifications", "bool"),
    "notify_doorbell": ("notify-doorbell", "bool"),
    "notify_motion": ("notify-motion", "bool"),
    "notify_alarm": ("notify-alarm", "bool"),
    "notification_preview_images": ("notification-preview-images", "bool"),
    "notification_summaries": ("notification-summaries", "bool"),
    "custom_notification_messages": ("custom-notification-messages", "bool"),
    "custom_doorbell_message": ("custom-doorbell-message", "str"),
    "custom_motion_message": ("custom-motion-message", "str"),
    "custom_alarm_message": ("custom-alarm-message", "str"),
    "camera_grid_size": ("camera-grid-size", "str"),
    "camera_grid_density_preset": ("camera-grid-density-preset", "str"),
    "camera_order": ("camera-order", "int-list"),
    "live_monitoring_grid_size": ("live-monitoring-grid-size", "str"),
    "live_monitoring_camera_order": ("live-monitoring-camera-order", "int-list"),
    "live_monitoring_hidden_camera_ids": ("live-monitoring-hidden-camera-ids", "int-list"),
    "live_monitoring_autostart": ("live-monitoring-autostart", "bool"),
    "live_monitoring_continue_on_page_exit": (
        "live-monitoring-continue-on-page-exit",
        "bool",
    ),
    "live_monitoring_keep_streams_in_focus": (
        "live-monitoring-keep-streams-in-focus",
        "bool",
    ),
    "live_monitoring_allow_six_streams": (
        "live-monitoring-allow-six-streams",
        "bool",
    ),
    "live_monitoring_unmute_on_start": (
        "live-monitoring-unmute-on-start",
        "bool",
    ),
    "event_history_next_auto_play": ("event-history-next-auto-play", "bool"),
    "background_service": ("background-service", "bool"),
    "autostart_login": ("autostart-login", "bool"),
    "autostart_background": ("autostart-background", "bool"),
    "show_tray_icon": ("show-tray-icon", "bool"),
    "snapshot_dir": ("snapshot-dir", "str"),
    "video_dir": ("video-dir", "str"),
    "create_camera_subfolders": ("create-camera-subfolders", "bool"),
    "open_folder_after_save": ("open-folder-after-save", "bool"),
}

_GSETTINGS_ENABLED = True
_MIGRATED_GSETTINGS_TO_JSON = False
_GRID_SIZES = {"small", "medium", "large"}

# In-memory cache for the parsed settings, keyed by (path, mtime), so the many
# config.load() callers don't re-read + re-parse + re-normalise the file on every
# call (e.g. per Ring event, per history row). Invalidated on save()/reset().
_cache_lock = threading.RLock()
_read_error: Path | None = None
_cached_config: dict[str, Any] | None = None
_cached_key: tuple[str, tuple[int, int, int] | None] | None = None


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_int_list(value: Any) -> list[int]:
    if not isinstance(value, list | tuple):
        return []
    result: list[int] = []
    for item in value:
        try:
            result.append(int(item))
        except (TypeError, ValueError, OverflowError):
            continue
    return result


def _coerce_grid_size(value: Any, default: str) -> str:
    result = str(value)
    return result if result in _GRID_SIZES else default


def _coerce_density_preset(value: Any, default: str) -> str:
    result = str(value)
    return result if result in {"balanced", "dense"} else default


def _coerce_path(value: Any, default: str) -> str:
    if not isinstance(value, str | Path):
        return default
    result = str(value).strip()
    return result if result and "\0" not in result else default


def _settings():
    if not _GSETTINGS_ENABLED:
        return None

    try:
        from gi.repository import Gio

        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return None
        return Gio.Settings.new(APP_ID)
    except Exception as exc:
        _log.debug("GSettings unavailable, using JSON config fallback: %s", exc)
        return None


def _read_json_file(path: Path | None = None) -> dict[str, Any] | None:
    path = path or CONFIG_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("Expected a settings object")
    return data


def _normalise_config(config: dict[str, Any]) -> dict[str, Any]:
    data = {key: config.get(key, default) for key, default in _DEFAULTS.items()}
    data["notification_rules"] = normalize_notification_rules(data["notification_rules"])
    if data["appearance"] not in ("system", "light", "dark"):
        data["appearance"] = "system"
    data["show_notifications"] = _coerce_bool(
        data["show_notifications"], _DEFAULTS["show_notifications"]
    )
    data["notify_doorbell"] = _coerce_bool(data["notify_doorbell"], _DEFAULTS["notify_doorbell"])
    data["notify_motion"] = _coerce_bool(data["notify_motion"], _DEFAULTS["notify_motion"])
    data["notify_alarm"] = _coerce_bool(data["notify_alarm"], _DEFAULTS["notify_alarm"])
    for key in (
        "notify_alarm_mode",
        "notify_alarm_sensor",
        "notify_alarm_health",
        "notify_alarm_connection",
        "alarm_notification_details",
    ):
        data[key] = _coerce_bool(data[key], _DEFAULTS[key])
    data["notification_preview_images"] = _coerce_bool(
        data["notification_preview_images"], _DEFAULTS["notification_preview_images"]
    )
    data["notification_summaries"] = _coerce_bool(
        data["notification_summaries"], _DEFAULTS["notification_summaries"]
    )
    data["custom_notification_messages"] = _coerce_bool(
        data["custom_notification_messages"], _DEFAULTS["custom_notification_messages"]
    )
    data["custom_doorbell_message"] = str(data["custom_doorbell_message"])
    data["custom_motion_message"] = str(data["custom_motion_message"])
    data["custom_alarm_message"] = str(data["custom_alarm_message"])
    data["camera_grid_size"] = _coerce_grid_size(
        data["camera_grid_size"], _DEFAULTS["camera_grid_size"]
    )
    data["camera_grid_density_preset"] = _coerce_density_preset(
        data["camera_grid_density_preset"],
        _DEFAULTS["camera_grid_density_preset"],
    )
    data["camera_order"] = _coerce_int_list(data["camera_order"])
    data["live_monitoring_grid_size"] = _coerce_grid_size(
        data["live_monitoring_grid_size"], _DEFAULTS["live_monitoring_grid_size"]
    )
    data["live_monitoring_camera_order"] = _coerce_int_list(data["live_monitoring_camera_order"])
    live_camera_ids = data["live_monitoring_camera_ids"]
    data["live_monitoring_camera_ids"] = (
        _coerce_int_list(live_camera_ids) if isinstance(live_camera_ids, list) else None
    )
    data["live_monitoring_hidden_camera_ids"] = _coerce_int_list(
        data["live_monitoring_hidden_camera_ids"]
    )
    data["live_monitoring_autostart"] = _coerce_bool(
        data["live_monitoring_autostart"], _DEFAULTS["live_monitoring_autostart"]
    )
    data["live_monitoring_continue_on_page_exit"] = _coerce_bool(
        data["live_monitoring_continue_on_page_exit"],
        _DEFAULTS["live_monitoring_continue_on_page_exit"],
    )
    data["live_monitoring_keep_streams_in_focus"] = _coerce_bool(
        data["live_monitoring_keep_streams_in_focus"],
        _DEFAULTS["live_monitoring_keep_streams_in_focus"],
    )
    data["live_monitoring_allow_six_streams"] = _coerce_bool(
        data["live_monitoring_allow_six_streams"], _DEFAULTS["live_monitoring_allow_six_streams"]
    )
    data["live_monitoring_unmute_on_start"] = _coerce_bool(
        data["live_monitoring_unmute_on_start"],
        _DEFAULTS["live_monitoring_unmute_on_start"],
    )
    data["event_history_next_auto_play"] = _coerce_bool(
        data["event_history_next_auto_play"], _DEFAULTS["event_history_next_auto_play"]
    )
    data["background_service"] = _coerce_bool(
        data["background_service"], _DEFAULTS["background_service"]
    )
    data["autostart_login"] = _coerce_bool(data["autostart_login"], _DEFAULTS["autostart_login"])
    data["autostart_background"] = _coerce_bool(
        data["autostart_background"], _DEFAULTS["autostart_background"]
    )
    data["show_tray_icon"] = _coerce_bool(data["show_tray_icon"], _DEFAULTS["show_tray_icon"])
    data["snapshot_dir"] = _coerce_path(data["snapshot_dir"], _DEFAULTS["snapshot_dir"])
    data["video_dir"] = _coerce_path(data["video_dir"], _DEFAULTS["video_dir"])
    data["create_camera_subfolders"] = _coerce_bool(
        data["create_camera_subfolders"], _DEFAULTS["create_camera_subfolders"]
    )
    data["open_folder_after_save"] = _coerce_bool(
        data["open_folder_after_save"], _DEFAULTS["open_folder_after_save"]
    )
    if not data["background_service"]:
        data["autostart_background"] = False
    if not data["autostart_login"]:
        data["autostart_background"] = False
    return data


def _load_json() -> dict[str, Any]:
    data = _read_json_file()
    if data is None and LEGACY_CONFIG_FILE != CONFIG_FILE:
        data = _read_json_file(LEGACY_CONFIG_FILE)
    if data is None:
        return dict(_DEFAULTS)
    result = _normalise_config(data)
    if "profiles" in data:
        if not isinstance(data["profiles"], dict):
            raise ValueError("Invalid saved account preferences")
        result["profiles"] = data["profiles"]
    return result


def _load_gsettings(settings) -> dict[str, Any]:
    config = dict(_DEFAULTS)
    available_keys = _available_gsettings_keys(settings)
    for app_key, (settings_key, value_type) in _KEYS.items():
        if settings_key not in available_keys:
            continue
        if value_type == "bool":
            config[app_key] = settings.get_boolean(settings_key)
        elif value_type == "str":
            config[app_key] = settings.get_string(settings_key)
        elif value_type == "int-list":
            config[app_key] = list(settings.get_value(settings_key).unpack())
    return config


def _write_json_file(config: dict[str, Any]) -> None:
    payload = _normalise_config(config)
    if "profiles" in config:
        payload["profiles"] = config["profiles"]
    path = CONFIG_FILE
    if path.is_symlink():
        path = path.resolve(strict=True)
        if not path.is_file() or path.stat().st_uid != os.getuid():
            raise OSError("The settings link must point to a user-owned regular file")
    atomic_write_json(path, payload, prefix=".settings-")


def _reset_gsettings(settings) -> None:
    available_keys = _available_gsettings_keys(settings)
    for settings_key, _value_type in _KEYS.values():
        if settings_key in available_keys:
            settings.reset(settings_key)


def _available_gsettings_keys(settings) -> set[str]:
    """Return keys from the schema actually installed on this system."""
    schema = getattr(settings, "settings_schema", None)
    if schema is None:
        try:
            schema = settings.get_property("settings-schema")
        except (AttributeError, TypeError):
            return set()
    try:
        return set(schema.list_keys())
    except (AttributeError, TypeError):
        return set()


def _migrate_existing_config_to_json() -> None:
    """Persist old JSON or GSettings values into the new JSON settings file."""
    global _MIGRATED_GSETTINGS_TO_JSON

    try:
        CONFIG_FILE.stat()
    except FileNotFoundError:
        pass
    else:
        return

    data = _read_json_file(LEGACY_CONFIG_FILE)
    if data is not None:
        _write_json_file(data)
        LEGACY_CONFIG_FILE.unlink(missing_ok=True)
        _log.info("Migrated legacy config.json to settings.json")
        return

    if _MIGRATED_GSETTINGS_TO_JSON:
        return
    _MIGRATED_GSETTINGS_TO_JSON = True

    settings = _settings()
    if settings is None:
        return
    available_keys = _available_gsettings_keys(settings)
    has_gsettings_values = any(
        settings.get_user_value(settings_key) is not None
        for settings_key, _value_type in _KEYS.values()
        if settings_key in available_keys
    )
    if not has_gsettings_values:
        return

    _write_json_file(_normalise_config(_load_gsettings(settings)))
    _reset_gsettings(settings)
    _log.info("Migrated GSettings values to settings.json")


_DEVICE_FIELDS = (
    "camera_order",
    "live_monitoring_camera_order",
    "live_monitoring_camera_ids",
    "live_monitoring_hidden_camera_ids",
    "live_monitoring_autostart",
)


def _for_profile(data, key):
    profiles = data.pop("profiles", {})
    if key is not None:
        saved = profiles.get(key, {})
        if not isinstance(saved, dict):
            raise ValueError("Invalid device preferences")
        scoped = _normalise_config(saved)
        for name in _DEVICE_FIELDS:
            data[name] = scoped[name]
        rules = normalize_notification_rules(data["notification_rules"])
        rules["devices"] = scoped["notification_rules"]["devices"]
        data["notification_rules"] = rules
        data["_profile"] = key
    return data


def load() -> dict:
    return _load_profile(profile.active_profile())


def _load_profile(key):
    global _read_error
    with _cache_lock:
        try:
            _migrate_existing_config_to_json()
            result = _for_profile(_load_cached(), key)
        except (OSError, ValueError, RecursionError) as exc:
            if _read_error != CONFIG_FILE:
                _log.warning("Cannot read settings (%s). Saving suspended.", type(exc).__name__)
            _read_error = CONFIG_FILE
            if _cached_key and _cached_key[0] == str(CONFIG_FILE) and _cached_key[1] is not None:
                try:
                    return _for_profile(copy.deepcopy(_cached_config), key)
                except ValueError:
                    pass
            return dict(
                defaults(),
                show_notifications=False,
                notification_preview_images=False,
                notification_summaries=False,
                notify_alarm=False,
                _critical_alarm_only=True,
            )
        _read_error = None
        return result


def read_failed() -> bool:
    with _cache_lock:
        return _read_error == CONFIG_FILE


def _load_cached() -> dict:
    global _cached_config, _cached_key
    try:
        info = CONFIG_FILE.stat()
        stamp = info.st_ino, info.st_mtime_ns, info.st_size
    except FileNotFoundError:
        stamp = None
    key = (str(CONFIG_FILE), stamp)
    if _cached_config is None or _cached_key != key:
        _cached_config = _load_json()
        _cached_key = key
    return copy.deepcopy(_cached_config)


def _invalidate_cache() -> None:
    global _cached_config, _cached_key
    with _cache_lock:
        _cached_config = None
        _cached_key = None


def update(changes: dict) -> None:
    """Merge a delayed edit with the current settings, not an earlier snapshot."""
    with _cache_lock:
        current = load()
        current.update(changes)
        save(current)


def save(config: dict) -> None:
    key = profile.active_profile()
    with _cache_lock:
        before = _load_profile(key)
        if read_failed():
            raise OSError("Restore or reset unreadable settings before saving")
        existing = _load_cached()
        profiles = existing.pop("profiles", {})
        value = _normalise_config(config)
        if config.get("_profile", key) != key:
            raise ValueError("The Ring account changed. Reopen preferences.")
        if key == "unbound" and (
            any(before[name] != value[name] for name in _DEVICE_FIELDS)
            or before["notification_rules"]["devices"] != value["notification_rules"]["devices"]
        ):
            raise ValueError("Sign in again to bind device preferences to this account.")
        if key is not None:
            saved = {name: value[name] for name in _DEVICE_FIELDS}
            saved["notification_rules"] = {"devices": value["notification_rules"]["devices"]}
            if key != "unbound":
                profiles[key] = saved
            for name in _DEVICE_FIELDS:
                value[name] = existing[name]
            value["notification_rules"]["devices"] = existing["notification_rules"].get(
                "devices", {}
            )
        if profiles:
            value["profiles"] = profiles
        _write_json_file(value)
        _invalidate_cache()


def defaults() -> dict[str, Any]:
    """Return a normalized copy of the default application settings."""
    return _normalise_config({})


def reset() -> dict[str, Any]:
    """Reset application settings to defaults and return the resulting config."""
    settings = _settings()
    if settings is not None:
        _reset_gsettings(settings)

    global _read_error
    with _cache_lock:
        for path in (CONFIG_FILE, LEGACY_CONFIG_FILE):
            try:
                _read_json_file(path)
            except (ValueError, RecursionError):
                path.rename(path.with_name(f"{path.name}.{uuid.uuid4().hex}.unreadable"))
            else:
                path.unlink(missing_ok=True)
        _read_error = None
        _invalidate_cache()
    return defaults()
