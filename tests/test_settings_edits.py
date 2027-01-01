from types import SimpleNamespace
from unittest.mock import Mock

from halo_gtk import config, live_layouts, settings_page
from halo_gtk.settings_page import SettingsPage
from halo_gtk.window import RingWindow


def test_camera_preferences_do_not_refresh_activity():
    window = SimpleNamespace(
        _active_page_name="history",
        _sync_appearance=Mock(),
        refresh=Mock(),
        enforce_live_monitoring_limits=Mock(),
        _history_page=Mock(),
    )
    RingWindow.refresh_camera_settings(window)
    window.refresh.assert_not_called()
    window.enforce_live_monitoring_limits.assert_called_once()
    window._history_page.refresh.assert_not_called()


def test_logout_and_reset_explain_scope_and_require_confirmation(monkeypatch):
    alert = Mock()
    monkeypatch.setattr(settings_page.Adw, "AlertDialog", alert)
    client = object()
    monkeypatch.setattr(settings_page, "get_client", lambda: client)
    page = SettingsPage.__new__(SettingsPage)
    page._set_account_buttons_sensitive = Mock()
    page._stop_main_window_runtime_streams = Mock()
    page._set_account_message = Mock(side_effect=AssertionError("logout before confirmation"))
    page._on_logout_clicked()
    assert "session" in alert.call_args.kwargs["body"].lower()
    alert.return_value.set_default_response.assert_called_with("cancel")
    page._on_logout_confirmed(None, "cancel", client)
    page._on_logout_confirmed(None, "logout", object())
    page._stop_main_window_runtime_streams.assert_not_called()
    page._on_reset_settings_clicked()
    assert "all accounts" in alert.call_args.kwargs["body"].lower()


def test_user_toggle_never_reverts_background_save(monkeypatch):
    stored = {"show_tray_icon": True, "custom_motion_message": "old"}

    def clicked():
        stored["custom_motion_message"] = "new"
        return False

    monkeypatch.setattr(config, "load", lambda: dict(stored))
    monkeypatch.setattr(config, "save", lambda value: stored.update(value))
    page = SettingsPage.__new__(SettingsPage)
    page._refreshing = False
    page._apply_app_settings = Mock()
    page._on_tray_toggled(SimpleNamespace(get_active=clicked), None)
    assert stored == {"show_tray_icon": False, "custom_motion_message": "new"}


def test_settings_write_preserves_link_and_replaces_target(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    target = tmp_path / "shared.json"
    target.write_text("{}")
    path.symlink_to(target.name)
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    config._write_json_file({"show_notifications": False})
    assert path.is_symlink()
    assert config._read_json_file(target)["show_notifications"] is False


def test_explicit_layout_reset_preserves_unreadable_copy(tmp_path, monkeypatch):
    path = tmp_path / "layouts.json"
    monkeypatch.setattr(live_layouts, "LAYOUTS_FILE", path)
    path.write_bytes(b"{broken")
    assert live_layouts.load_layouts() == [] and live_layouts.read_failed()
    live_layouts.delete_all_layouts()
    assert live_layouts.load_layouts() == [] and not live_layouts.read_failed()
    [backup] = tmp_path.glob("layouts.json.*.unreadable")
    assert backup.read_bytes() == b"{broken"
