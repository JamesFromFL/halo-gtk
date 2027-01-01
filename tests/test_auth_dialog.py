"""Authentication submission lifecycle regressions without contacting Ring."""

from types import SimpleNamespace

from halo_gtk.auth_dialog import AuthDialog


def test_loading_guard_rejects_programmatic_enter_key_resubmission():
    # Entry activation emits clicked directly, even when the button is insensitive.
    page = SimpleNamespace(_loading=True)

    AuthDialog._on_sign_in_clicked(page)


def test_loading_disables_and_reenables_the_verification_code_entry():
    changes = []
    page = SimpleNamespace(
        _loading=False,
        _sign_in_btn=SimpleNamespace(
            set_sensitive=lambda _value: None,
            set_label=lambda _value: None,
        ),
        _email_row=SimpleNamespace(set_sensitive=lambda _value: None),
        _password_row=SimpleNamespace(set_sensitive=lambda _value: None),
        _otp_row=SimpleNamespace(set_sensitive=changes.append),
        _otp_group=SimpleNamespace(get_visible=lambda: True),
    )

    AuthDialog._set_loading(page, True)
    assert page._loading is True
    AuthDialog._set_loading(page, False)

    assert page._loading is False
    assert changes == [False, True]


def test_dismissing_during_auth_cannot_publish_or_save_credentials(monkeypatch):
    import pytest

    from halo_gtk import ring_client as rc

    previous = object()
    saved = []
    monkeypatch.setattr(rc, "_client", previous)
    attempt = rc.SignInAttempt()
    dialog = SimpleNamespace(
        _attempt=attempt, _dismissed=False, force_close=lambda: saved.append("closed")
    )
    candidate = SimpleNamespace(
        authenticate=lambda *_: AuthDialog._on_close_attempt(dialog),
        _activate_auth_token_persistence=lambda _: saved.append("written"),
        stop=lambda: saved.append("stopped"),
    )
    monkeypatch.setattr(rc, "_new_session_candidate", lambda: candidate)
    with pytest.raises(rc.SessionSupersededError):
        rc.init_client("name", "test", attempt=attempt)
    assert saved == ["closed", "stopped"]
    assert dialog._dismissed and rc.get_client() is previous


def test_refresh_restarts_exited_services_without_duplicate_owners(monkeypatch):
    from concurrent.futures import Future

    from halo_gtk import ring_client as rc

    client = rc.RingClient()
    client._ring = object()
    client._published_generation = 12
    monkeypatch.setattr(rc, "_client", client)
    monkeypatch.setattr(rc, "_active_client_generation", 12)
    monkeypatch.setattr(client, "_run", lambda coro: coro.close())
    client._listener_future = Future()
    client._listener_future.set_result(None)
    client._alarm_future = Future()
    client._alarm_future.cancel()
    client._privacy_future = Future()
    submitted = []

    def submit(coro):
        submitted.append(coro.cr_code.co_name)
        coro.close()
        return Future()

    monkeypatch.setattr(client, "submit", submit)
    client.refresh_session_token()
    client.refresh_session_token()
    assert submitted == ["_async_listen", "_async_run_alarm"]


def test_sign_in_refreshes_main_and_settings(monkeypatch):
    from halo_gtk import app, auth_dialog

    calls = []

    class Settings:
        def refresh(self):
            calls.append("settings")

    monkeypatch.setattr(app, "SettingsWindow", Settings)
    main = SimpleNamespace(refresh=lambda: calls.append("main"))
    instance = SimpleNamespace(get_main_window=lambda: main, get_windows=lambda: [main, Settings()])
    monkeypatch.setattr(auth_dialog.Gtk.Application, "get_default", lambda: instance)
    assert AuthDialog._on_auth_success(SimpleNamespace(force_close=lambda: None)) is False
    assert calls == ["main", "settings"]


def test_sign_in_never_shows_raw_provider_errors(monkeypatch):
    from halo_gtk import auth_dialog, ring_client

    def fail(*args, **kwargs):
        raise RuntimeError("Private diagnostic")

    monkeypatch.setattr(ring_client, "init_client", fail)
    monkeypatch.setattr(auth_dialog.GLib, "idle_add", lambda fn, *args: fn(*args))
    shown = []
    dialog = SimpleNamespace(_attempt=None, _dismissed=False, _show_error=shown.append)
    AuthDialog._authenticate(dialog, "fixture", "fixture", None)
    assert shown and "Private" not in shown[0]
