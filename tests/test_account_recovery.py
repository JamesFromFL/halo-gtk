"""Exercise the boundaries between startup, serialized refresh and sign-out."""

import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from halo_gtk import account_recovery as recovery
from halo_gtk import app, settings_page
from halo_gtk import ring_client as rc


@pytest.fixture
def signed_out(monkeypatch):
    for key, value in {
        "_client": None,
        "_active_client_generation": 0,
        "_session_generation": 0,
        "_account_email_cache": None,
        "_account_email_loaded": True,
        "_listener_state": rc.LISTENER_OFFLINE,
    }.items():
        monkeypatch.setattr(rc, key, value)
    for name in ("_clear_token", "clear_ring_account_email", "clear_ring_event_credentials"):
        monkeypatch.setattr(rc, name, Mock())


def test_failed_clear_blocks_restart_until_settings_retry(signed_out, monkeypatch):
    monkeypatch.setattr(rc, "_clear_token", Mock(side_effect=[OSError("locked"), None]))
    with pytest.raises(OSError):
        rc.logout_client()
    assert rc.get_client() is None
    # Start again without the in-memory flag. The on-disk receipt survives.
    recovery._clearing = False
    load = Mock(return_value=None)
    monkeypatch.setattr(rc, "_load_token", load)
    assert rc.init_client_from_cache() is None
    load.assert_not_called()
    page = SimpleNamespace(
        _account_email_client=None,
        _update_connection_health=lambda: None,
        _login_status_row=Mock(),
        _account_email_row=Mock(),
        _refresh_session_button=Mock(),
        _logout_button=Mock(),
        _finish_logout=Mock(),
    )
    settings_page.SettingsPage._refresh_account(page)
    page._logout_button.set_sensitive.assert_called_once_with(True)
    page._logout_button.set_label.assert_called_once_with("Retry cleanup")
    monkeypatch.setattr(settings_page.GLib, "idle_add", lambda f, *args: f(*args))
    settings_page.SettingsPage._logout_worker(page, True)
    page._finish_logout.assert_called_once_with(None)
    assert not recovery.cleanup_pending()
    assert rc.init_client_from_cache() is None
    load.assert_called_once()
    assert rc._clear_token.call_count == 2
    assert not rc.retry_credential_cleanup()


@pytest.mark.asyncio
async def test_refresh_waits_for_storage_without_stalling_ring_loop(signed_out, monkeypatch):
    client = SimpleNamespace(_published_generation=0)
    monkeypatch.setattr(rc, "_client", client)
    release = threading.Event()
    started = threading.Event()

    def save(token):
        started.set()
        assert release.wait(2)

    monkeypatch.setattr(rc, "_save_token", save)

    async def rotate():
        rc._save_token_for_client(client, 0, {"value": "fake"})
        return {"value": "fake"}

    auth = SimpleNamespace(async_refresh_tokens=rotate, async_query=AsyncMock())
    assert rc._install_serialized_auth_refresh(auth)
    refresh = asyncio.create_task(auth.async_refresh_tokens())
    try:
        async with asyncio.timeout(1):
            while not started.is_set():
                await asyncio.sleep(0.005)
            # Both media and the alarm listener use this loop.
            await asyncio.sleep(0.01)
            assert not refresh.done()
    finally:
        release.set()
    assert await refresh == {"value": "fake"}
    monkeypatch.setattr(rc, "_save_token", Mock(side_effect=OSError("locked")))
    with pytest.raises(OSError, match="locked"):
        await auth.async_refresh_tokens()


@pytest.mark.asyncio
async def test_cancelled_request_cannot_cancel_rotated_token_save(signed_out, monkeypatch):
    client = SimpleNamespace(_published_generation=0)
    monkeypatch.setattr(rc, "_client", client)
    release = threading.Event()
    blocker = rc._credential_worker.submit(release.wait, 3)
    saved = []
    monkeypatch.setattr(rc, "_save_token", saved.append)

    async def rotate():
        rc._save_token_for_client(client, 0, {"value": "fake"})

    auth = SimpleNamespace(async_refresh_tokens=rotate, async_query=AsyncMock())
    assert rc._install_serialized_auth_refresh(auth)
    refresh = asyncio.create_task(auth.async_refresh_tokens())
    try:
        await asyncio.sleep(0)
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    finally:
        release.set()
    assert await asyncio.wrap_future(blocker)
    await asyncio.wrap_future(rc._credential_worker.submit(lambda: None))
    assert saved == [{"value": "fake"}]


class RestoreHarness:
    _quitting = False
    _restore_thread = None
    _restore_retry_attempt = 0
    _restore_retry_id = 0
    _restore_retry_generation = None
    _restore_session_worker = app.RingApplication._restore_session_worker
    _finish_session_restore = app.RingApplication._finish_session_restore
    _show_restore_error = app.RingApplication._show_restore_error
    _retry_restore = app.RingApplication._retry_restore
    _start_session_restore = app.RingApplication._start_session_restore
    _cancel_restore_retry = app.RingApplication._cancel_restore_retry
    _on_network_changed = app.RingApplication._on_network_changed
    restore_retry_pending = app.RingApplication.restore_retry_pending

    def get_main_window(self):
        return None


@pytest.mark.parametrize("replaced", [True, False])
def test_hidden_startup_recovers_or_defers_to_newer_session(signed_out, monkeypatch, replaced):
    timers = []
    monkeypatch.setattr(app.GLib, "idle_add", lambda fn, *args: fn(*args))
    monkeypatch.setattr(
        app.GLib, "timeout_add_seconds", lambda delay, fn: timers.append((delay, fn)) or 11
    )
    load = Mock(side_effect=[OSError("locked"), {"test": "token"}])
    monkeypatch.setattr(rc, "_load_token", load)
    client = SimpleNamespace(authenticate_from_token=Mock(), start=Mock())
    monkeypatch.setattr(rc, "_new_session_candidate", lambda: client)
    harness = RestoreHarness()
    harness._restore_session_worker(0)
    assert harness.restore_retry_pending()
    assert timers[0][0] == 5
    if replaced:
        rc.logout_client()

    def run(**kw):
        return SimpleNamespace(start=lambda: kw["target"](*kw["args"]))

    monkeypatch.setattr(app, "threading", SimpleNamespace(Thread=run))
    timers[0][1]()
    assert load.call_count == (1 if replaced else 2)
    assert client.start.call_count == (0 if replaced else 1)
    assert not harness.restore_retry_pending()
    assert len(timers) == 1


def test_connection_receipt_contains_only_timestamp():
    when = datetime.now().astimezone()
    recovery.record_connection(when)
    recovery._last_connection = None
    recovery.load_connection_time()
    assert when.strftime("%X") in recovery.last_connection_label()
    recovery.begin_cleanup()
    recovery.finish_cleanup()
    recovery.load_connection_time()
    assert recovery._last_connection is None


def test_retained_secret_requires_retry_but_missing_item_is_already_clear(monkeypatch):
    from halo_gtk import secret_store

    secret = Mock()
    secret.password_clear_sync.return_value = False
    secret.password_lookup_sync.side_effect = ["retained", None]
    monkeypatch.setattr(secret_store, "_secret_module", lambda: secret)
    monkeypatch.setattr(secret_store, "_schema", lambda: None)
    with pytest.raises(secret_store.SecretStoreError, match="retained"):
        secret_store.clear_ring_account_email()
    secret_store.clear_ring_account_email()


def test_network_recovery_replaces_pending_timer_and_stops_when_no_token(signed_out, monkeypatch):
    source_remove = Mock()
    monkeypatch.setattr(app.GLib, "source_remove", source_remove)
    monkeypatch.setattr(app.GLib, "idle_add", lambda fn, *args: fn(*args))
    load = Mock(return_value=None)
    monkeypatch.setattr(rc, "_load_token", load)

    def run(**kw):
        return SimpleNamespace(start=lambda: kw["target"](*kw["args"]))

    monkeypatch.setattr(app, "threading", SimpleNamespace(Thread=run))
    harness = RestoreHarness()
    harness._restore_retry_generation = 0
    harness._restore_retry_id = 42
    harness._on_network_changed(None, False)
    load.assert_not_called()
    harness._on_network_changed(None, True)
    source_remove.assert_called_once_with(42)
    load.assert_called_once()
    assert not harness.restore_retry_pending()


async def test_cancelled_caller_leaves_renewal_running(signed_out, monkeypatch):
    client = SimpleNamespace(_published_generation=0)
    monkeypatch.setattr(rc, "_client", client)
    entered, release = asyncio.Event(), asyncio.Event()
    saved = []
    monkeypatch.setattr(rc, "_save_token", saved.append)

    async def rotate():
        entered.set()
        await release.wait()
        rc._save_token_for_client(client, 0, {"value": "rotated"})

    auth = SimpleNamespace(async_refresh_tokens=rotate, async_query=AsyncMock())
    assert rc._install_serialized_auth_refresh(auth)
    caller = asyncio.create_task(auth.async_refresh_tokens())
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    for _ in range(100):
        if saved:
            break
        await asyncio.sleep(0.005)
    assert saved == [{"value": "rotated"}]


@pytest.mark.parametrize("failures", [1, 2])
def test_rotation_retries_latest_save_before_shutdown(signed_out, monkeypatch, failures):
    client = rc.RingClient()
    client._published_generation = 0
    monkeypatch.setattr(rc, "_client", client)
    save = Mock(side_effect=[OSError()] * failures + [None])
    monkeypatch.setattr(rc, "_save_token", save)
    if failures == 2:
        with pytest.raises(OSError):
            rc._save_token_for_client(client, 0, {"value": "latest"})
    else:
        rc._save_token_for_client(client, 0, {"value": "latest"})
    assert save.call_count == 2
    rc.shutdown_client()
    assert save.call_count == failures + 1
    assert save.call_args.args == ({"value": "latest"},)


async def test_revoked_refresh_updates_ui_only_for_active_generation(signed_out, monkeypatch):
    from gi.repository import Gio, GLib
    from oauthlib.oauth2 import InvalidGrantError
    from ring_doorbell import AuthenticationError

    client = rc.RingClient()
    client._published_generation = 0
    monkeypatch.setattr(rc, "_client", client)
    queued = []
    monkeypatch.setattr(GLib, "idle_add", lambda fn, *args: queued.append((fn, args)))
    application = Mock()
    monkeypatch.setattr(Gio.Application, "get_default", lambda: application)
    monkeypatch.setattr(app, "refresh_account_windows", Mock())

    async def reject():
        raise AuthenticationError("denied") from InvalidGrantError()

    auth = SimpleNamespace(async_refresh_tokens=reject, async_query=AsyncMock())
    rc._install_serialized_auth_refresh(auth)
    client._finish_authentication(auth, SimpleNamespace(auth=auth))
    for _ in range(2):
        with pytest.raises(AuthenticationError):
            await auth.async_refresh_tokens()
    assert not client.is_authenticated
    for fn, args in queued:
        fn(*args)
    application.send_notification.assert_called_once()
    application._tray.set_attention.assert_called_once()
    app.refresh_account_windows.assert_called_once()


def test_background_restore_failure_raises_one_notice_and_marks_tray(signed_out):
    harness = RestoreHarness()
    harness._start_background = True
    harness._restore_retry_generation = 0
    harness.send_notification = Mock()
    harness._tray = Mock()
    harness._show_restore_error()
    harness._show_restore_error()
    harness.send_notification.assert_called_once()
    assert harness._tray.set_attention.call_args.args[0]


@pytest.fixture
def failed_rotation(signed_out, monkeypatch):
    client = rc.RingClient()
    client._published_generation = 0
    monkeypatch.setattr(rc, "_client", client)
    timers = []
    monkeypatch.setattr(threading.Timer, "start", lambda timer: timers.append(timer))
    save = Mock(side_effect=OSError("locked"))
    monkeypatch.setattr(rc, "_save_token", save)
    with pytest.raises(OSError):
        rc._save_token_for_client(client, 0, {"value": "first"})
    return client, save, timers


def _fire_rotation_timer(timer):
    # Simulate a callback that has already started, even after cancellation.
    timer.function(*timer.args, **timer.kwargs)
    rc._credential_worker.submit(lambda: None).result(timeout=2)


def test_rotation_recovers_while_running_with_bounded_backoff(failed_rotation):
    client, save, timers = failed_rotation
    delays = (2, 4, 8, 16, 32, 64, 128, 256, 300, 300)
    for index, delay in enumerate(delays):
        assert len(timers) == 1
        timer = timers.pop()
        assert timer.interval == delay
        assert timer.daemon
        before = save.call_count
        if index == len(delays) - 1:
            save.side_effect = None
        _fire_rotation_timer(timer)
        assert save.call_count == before + 1
        assert save.call_args.args == ({"value": "first"},)
    assert timers == []
    assert client._unsaved_rotation is None


def test_new_rotation_supersedes_pending_retry(failed_rotation):
    client, save, timers = failed_rotation
    first = timers.pop()
    with pytest.raises(OSError):
        rc._save_token_for_client(client, 0, {"value": "second"})
    assert first.finished.is_set()
    save.side_effect = None
    _fire_rotation_timer(first)
    assert save.call_count == 4
    _fire_rotation_timer(timers.pop())
    assert save.call_count == 5
    assert save.call_args.args == ({"value": "second"},)
    assert client._unsaved_rotation is None


@pytest.mark.parametrize("retire", ["logout", "generation", "shutdown", "revoked"])
def test_retired_rotation_cannot_write_again(failed_rotation, retire, monkeypatch):
    client, save, timers = failed_rotation
    timer = timers.pop()
    if retire == "generation":
        monkeypatch.setattr(rc, "_active_client_generation", 1)
    elif retire == "logout":
        assert rc.logout_client(expected_client=client)
    elif retire == "revoked":
        from gi.repository import GLib

        monkeypatch.setattr(GLib, "idle_add", Mock())
        monkeypatch.setattr(rc, "is_ring_grant_rejected", lambda _: True)
        client._authenticated = True
        client._ring = Mock()
        client._on_refresh_failure(RuntimeError())
    else:
        rc.shutdown_client()
    if retire != "generation":
        assert timer.finished.is_set()
        assert client._unsaved_rotation is None
    save.reset_mock()
    _fire_rotation_timer(timer)
    save.assert_not_called()
    assert timers == []
