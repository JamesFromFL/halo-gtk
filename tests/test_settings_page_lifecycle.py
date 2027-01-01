"""Focused lifecycle tests for Ring account actions in Settings."""

from types import SimpleNamespace

from oauthlib.oauth2 import InvalidGrantError
from ring_doorbell import AuthenticationError

from halo_gtk import settings_page
from halo_gtk.settings_page import SettingsPage


class _ImmediateThread:
    def __init__(self, *, target, args=(), daemon=None):
        self._target = target
        self._args = args

    def start(self):
        self._target(*self._args)


def test_explicit_logout_stops_runtime_before_client_teardown(monkeypatch):
    order = []
    page = SettingsPage.__new__(SettingsPage)
    page._set_account_buttons_sensitive = lambda _sensitive: None
    page._set_account_message = lambda _message: None
    page._stop_main_window_runtime_streams = lambda: order.append("stop-runtime")
    page._logout_worker = lambda *_: order.append("logout-client")
    monkeypatch.setattr(settings_page.threading, "Thread", _ImmediateThread)

    page._on_logout_confirmed(None, "logout", settings_page.get_client())

    assert order == ["stop-runtime", "logout-client"]


def test_logout_cleanup_error_still_refreshes_retired_client_state():
    calls = []
    page = SettingsPage.__new__(SettingsPage)
    page._account_email_cache = "person@example.com"
    page._account_email_loading = True
    page._set_account_buttons_sensitive = lambda value: calls.append(("buttons", value))
    page._set_account_message = lambda message: calls.append(("message", message))
    page.refresh = lambda: calls.append(("refresh-settings", None))
    page._refresh_main_window = lambda: calls.append(("refresh-window", None))

    result = page._finish_logout("secret service unavailable")

    assert result == settings_page.GLib.SOURCE_REMOVE
    assert page._account_email_cache is None
    assert page._account_email_loading is False
    assert calls == [
        ("buttons", True),
        (
            "message",
            "Logged out of Ring, but local credentials could not be cleared: "
            "secret service unavailable",
        ),
        ("refresh-settings", None),
        ("refresh-window", None),
    ]


def test_rejected_refresh_stops_runtime_before_expected_client_logout(monkeypatch):
    order = []

    class RejectedClient:
        def refresh_session_token(self):
            order.append("refresh")
            raise AuthenticationError("expired") from InvalidGrantError()

    client = RejectedClient()
    page = SettingsPage.__new__(SettingsPage)
    page._stop_main_window_runtime_streams = lambda: order.append("stop-runtime")
    page._finish_rejected_session_logout = lambda logged_out, error: (
        order.append(("finish", logged_out, error)) or False
    )

    def logout_client(*, expected_client=None):
        assert expected_client is client
        order.append("logout-client")
        return True

    monkeypatch.setattr(settings_page, "get_client", lambda: client)
    monkeypatch.setattr(settings_page, "logout_client", logout_client)
    monkeypatch.setattr(settings_page.threading, "Thread", _ImmediateThread)
    monkeypatch.setattr(
        settings_page.GLib,
        "idle_add",
        lambda callback, *args: callback(*args),
    )

    page._refresh_session(client)

    assert order == [
        "refresh",
        "stop-runtime",
        "logout-client",
        ("finish", True, None),
    ]


def test_rejected_refresh_does_not_logout_a_replacement_client(monkeypatch):
    old_client = object()
    replacement = object()
    page = SettingsPage.__new__(SettingsPage)
    finishes = []
    page._finish_refresh_session = lambda success, message, prompt: (
        finishes.append((success, message, prompt)) or False
    )
    page._stop_main_window_runtime_streams = lambda: (_ for _ in ()).throw(
        AssertionError("replacement session runtime must remain active")
    )
    monkeypatch.setattr(settings_page, "get_client", lambda: replacement)

    assert page._begin_rejected_session_logout(old_client) is False
    assert finishes == [
        (
            False,
            "The Ring session changed while it was being refreshed.",
            False,
        )
    ]


def test_grid_density_selection_is_persisted_and_refreshes_the_main_window(monkeypatch):
    page = SettingsPage.__new__(SettingsPage)
    page._refreshing = False
    refreshed = []
    saved = []
    page._refresh_main_window = lambda **kwargs: refreshed.append(kwargs["preferences"])
    monkeypatch.setattr(settings_page._config, "load", lambda: {"show_notifications": True})
    monkeypatch.setattr(settings_page._config, "save", lambda cfg: saved.append(cfg))

    class Combo:
        @staticmethod
        def get_selected():
            return 1

    page._on_grid_density_selected(Combo(), None)

    assert saved == [
        {
            "show_notifications": True,
            "camera_grid_density_preset": "dense",
        }
    ]
    assert refreshed == [True]


def test_refreshing_six_stream_switch_does_not_refresh_main_window():
    page = SettingsPage.__new__(SettingsPage)
    page._refreshing = True
    refreshed = []
    page._save_bool_setting = lambda *_args: refreshed.append("saved")
    page._refresh_main_window = lambda: refreshed.append("refreshed")

    page._on_live_monitoring_allow_six_toggled(object(), None)

    assert refreshed == []


def test_camera_alert_health_distinguishes_periodic_checks_and_sign_out(monkeypatch):
    alerts, alarm = [], []
    page = SimpleNamespace(
        _push_status_row=SimpleNamespace(set_subtitle=alerts.append),
        _alarm_status_row=SimpleNamespace(set_subtitle=alarm.append),
    )
    client = SimpleNamespace(
        is_authenticated=True,
        get_alarm_snapshot=lambda: SimpleNamespace(status=SimpleNamespace(value="connected")),
    )
    monkeypatch.setattr(settings_page, "get_client", lambda: client)
    monkeypatch.setattr(settings_page.account_recovery, "last_connection_label", lambda: "Earlier")
    monkeypatch.setattr(settings_page, "listener_state", lambda: settings_page.LISTENER_POLLING)
    SettingsPage._update_connection_health(page)
    assert "periodically" in alerts[-1] and "late or be missed" in alerts[-1]
    assert "Earlier" not in alerts[-1]
    assert alarm[-1] == "Connected"

    monkeypatch.setattr(settings_page, "listener_state", lambda: settings_page.LISTENER_CONNECTED)
    SettingsPage._update_connection_health(page)
    assert alerts[-1] == "Connected · Earlier"

    client.is_authenticated = False
    SettingsPage._update_connection_health(page)
    assert alerts[-1] == alarm[-1] == "Offline"


def test_account_switch_discards_previous_account_email_cache(monkeypatch):
    client = SimpleNamespace(is_authenticated=True)
    subtitles = []
    started = []
    page = SimpleNamespace(
        _account_email_client=object(),
        _account_email_cache="old@example.com",
        _account_email_loading=True,
        _update_connection_health=lambda: None,
        _login_status_row=SimpleNamespace(set_subtitle=lambda _value: None),
        _refresh_session_button=SimpleNamespace(set_sensitive=lambda _value: None),
        _logout_button=SimpleNamespace(
            set_sensitive=lambda _value: None, set_label=lambda _value: None
        ),
        _account_email_row=SimpleNamespace(set_subtitle=subtitles.append),
        _load_account_email=lambda _client: None,
    )
    monkeypatch.setattr(settings_page, "get_client", lambda: client)
    monkeypatch.setattr(
        settings_page.threading,
        "Thread",
        lambda **kwargs: SimpleNamespace(start=lambda: started.append(kwargs["args"])),
    )

    SettingsPage._refresh_account(page)

    assert page._account_email_client is client
    assert page._account_email_cache is None
    assert subtitles == ["Loading..."]
    assert started == [(client,)]


def test_delayed_account_email_result_does_not_overwrite_new_account(monkeypatch):
    current = object()
    page = SimpleNamespace(
        _account_email_client=current,
        _account_email_cache="new@example.com",
        _account_email_loading=True,
    )
    monkeypatch.setattr(settings_page, "get_client", lambda: current)

    SettingsPage._finish_load_account_email(page, "old@example.com", object())

    assert page._account_email_cache == "new@example.com"
    assert page._account_email_loading is True


def test_successful_sign_out_explains_local_scope():
    page = SettingsPage.__new__(SettingsPage)
    messages = []
    page._set_account_buttons_sensitive = lambda *_: None
    page._set_account_message = messages.append
    page.refresh = lambda: None
    page._refresh_main_window = lambda: None
    page._finish_logout(None)
    assert "this computer" in messages[0] and "Control Center" in messages[0]


def test_portalless_choosers_live_until_response_and_release(monkeypatch, tmp_path):
    import gc
    import weakref

    refs = []

    class Chooser:
        def __init__(self, **kwargs):
            refs.append(weakref.ref(self))

        def connect(self, signal, callback, arg):
            assert signal == "response"
            self.callback, self.arg = callback, arg

        def set_current_name(self, name):
            pass

        def set_current_folder(self, folder):
            pass

        def show(self):
            pass

        def destroy(self):
            pass

    monkeypatch.setattr(settings_page.Gtk, "FileChooserNative", Chooser)
    monkeypatch.setattr(settings_page._config, "load", lambda: {"video_dir": tmp_path})
    page = SettingsPage.__new__(SettingsPage)
    page.get_root = lambda: None
    page._file_choosers = set()
    page._on_choose_folder_clicked(None, "video_dir")
    page._choose_export_path(None, "summary")
    gc.collect()
    assert len(refs) == 2 and all(ref() is not None for ref in refs)
    for ref in refs:
        dialog = ref()
        dialog.callback(dialog, settings_page.Gtk.ResponseType.CANCEL, dialog.arg)
        del dialog
    gc.collect()
    assert all(ref() is None for ref in refs)
