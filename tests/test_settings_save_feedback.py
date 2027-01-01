"""Local save failures preserve persisted controls and expose an outcome."""

import threading
from types import SimpleNamespace

import pytest
from ring_doorbell import RingError

from halo_gtk import settings_page as module


def test_disk_failure_reverts_tray_switch_without_app_side_effect(monkeypatch):
    page = module.SettingsPage.__new__(module.SettingsPage)
    page._refreshing = False
    switch = SimpleNamespace(active=False)
    switch.get_active = lambda: switch.active
    messages, applied = [], []
    persisted = {"show_tray_icon": True}
    page.refresh = lambda: setattr(switch, "active", persisted["show_tray_icon"])
    page._show_save_error = messages.append
    page._apply_app_settings = lambda: applied.append(True)
    monkeypatch.setattr(module._config, "load", lambda: dict(persisted))

    def fail(_cfg):
        raise OSError("disk full")

    monkeypatch.setattr(module._config, "save", fail)
    page._on_tray_toggled(switch, None)
    assert switch.active is True and persisted == {"show_tray_icon": True}
    assert len(messages) == 1 and "Could not save" in messages[0]
    assert applied == []


@pytest.fixture
def messages_page(monkeypatch):
    page = module.SettingsPage.__new__(module.SettingsPage)
    page._refreshing = False
    page._pending_messages = {}
    page._writing_messages = {}
    page._message_timeout = 0
    page._close_after_save = None
    monkeypatch.setattr(module.GLib, "idle_add", lambda callback, *args: callback(*args))
    return page


def test_entry_save_failure_restores_persisted_text(monkeypatch, messages_page):
    page = messages_page
    row = SimpleNamespace(text="changed")
    row.get_text = lambda: row.text
    messages = []
    finished = threading.Event()
    page._show_save_error = lambda msg: (messages.append(msg), finished.set())
    page.refresh = lambda: setattr(row, "text", "saved")
    monkeypatch.setattr(module._config, "load", lambda: {"custom_motion_message": "saved"})
    monkeypatch.setattr(
        module._config, "save", lambda _cfg: (_ for _ in ()).throw(OSError("read only"))
    )
    page._on_custom_message_changed(row, None, "custom_motion_message")
    closed = []
    assert page.defer_close_for_messages(lambda: closed.append(True))
    assert finished.wait(2) and not closed
    assert row.text == "saved" and len(messages) == 1
    assert page._close_after_save is None
    # The failed close was cancelled. A new close can keep the prior setting.
    assert not page.defer_close_for_messages(lambda: closed.append(True))


def test_failed_config_save_restores_autostart_file(monkeypatch):
    page = module.SettingsPage.__new__(module.SettingsPage)
    messages, writes, refreshes = [], [], []
    page._show_save_error = messages.append
    page.refresh = lambda: refreshes.append(True)
    monkeypatch.setattr(module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(
        module.autostart,
        "set_enabled",
        lambda enabled, *, background: writes.append((enabled, background)),
    )
    monkeypatch.setattr(
        module._config, "save", lambda _cfg: (_ for _ in ()).throw(OSError("disk full"))
    )
    assert (
        page._save_autostart_config(
            {"autostart_login": True, "autostart_background": True},
            {"autostart_login": False, "autostart_background": False},
        )
        is False
    )
    assert writes == [(True, True), (False, False)]
    assert messages and refreshes


def test_autostart_write_failure_does_not_publish_config(monkeypatch):
    page = module.SettingsPage.__new__(module.SettingsPage)
    messages, saved = [], []
    page._show_save_error = messages.append
    page.refresh = lambda: None
    monkeypatch.setattr(module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(
        module.autostart,
        "set_enabled",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("permission denied")),
    )
    monkeypatch.setattr(module._config, "save", saved.append)
    assert (
        page._save_autostart_config(
            {"autostart_login": True, "autostart_background": False},
            {},
        )
        is False
    )
    assert saved == [] and len(messages) == 1


def test_directory_paths_and_account_email_are_rendered_literally(monkeypatch):
    values = []
    client = SimpleNamespace(is_authenticated=True)
    page = module.SettingsPage.__new__(module.SettingsPage)
    page._account_email_client = client
    page._account_email_row = SimpleNamespace(set_subtitle=values.append)
    page._snapshot_dir_row = SimpleNamespace(set_subtitle=values.append)
    page._video_dir_row = SimpleNamespace(set_subtitle=values.append)
    page._camera_subfolders_switch = object()
    page._open_folder_after_save_switch = object()
    page._set_switch_active = lambda *_args: None
    page._display_path = lambda text: text
    monkeypatch.setattr(module, "get_client", lambda: client)
    page._finish_load_account_email("a&<b>@example.test", client)
    page._refresh_directories({"snapshot_dir": "/tmp/a&b", "video_dir": "/tmp/<front>"})
    assert values == ["a&amp;&lt;b&gt;@example.test", "/tmp/a&amp;b", "/tmp/&lt;front&gt;"]


def test_dynamic_status_error_text_is_escaped():
    values = []
    page = module.SettingsPage.__new__(module.SettingsPage)
    row = SimpleNamespace(set_subtitle=values.append, set_visible=lambda _value: None)
    for name in ("storage", "advanced", "account", "live_monitoring"):
        setattr(page, f"_{name}_message_row", row)
        getattr(page, f"_set_{name}_message")("Error: <folder> & permission")
    assert values == ["Error: &lt;folder&gt; &amp; permission"] * 4


@pytest.mark.parametrize("operation", ["refresh", "logout", "rejected_logout"])
def test_account_worker_error_does_not_render_signed_query(monkeypatch, operation):
    page = module.SettingsPage.__new__(module.SettingsPage)
    displayed = []
    page._account_message_row = SimpleNamespace(
        set_subtitle=displayed.append,
        set_visible=lambda _value: None,
    )
    page._set_account_buttons_sensitive = lambda _value: None
    page.refresh = page._refresh_main_window = page._show_sign_in_dialog = lambda: None

    def fail(*_args, **_kwargs):
        raise RingError("https://api.ring.invalid/request?X-Amz-Signature=secret-token")

    monkeypatch.setattr(module, "logout_client", fail)
    monkeypatch.setattr(module.GLib, "idle_add", lambda callback, *args: callback(*args))
    if operation == "refresh":
        page._refresh_session(SimpleNamespace(refresh_session_token=fail))
    elif operation == "logout":
        page._logout_worker()
    else:
        page._rejected_session_logout_worker(object())
    assert len(displayed) == 1
    assert "secret-token" not in displayed[0] and "Signature" not in displayed[0]
    assert "https://" not in displayed[0]


def test_typing_coalesces_and_close_waits_for_last_write_without_blocking(
    monkeypatch, messages_page
):
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    writes = []

    def delayed(changes):
        writes.append(changes)
        started.set()
        assert release.wait(3)

    page = messages_page
    monkeypatch.setattr(module._config, "update", delayed)
    row = SimpleNamespace(get_text=lambda: row.text)
    for row.text in ("F", "Fr", "Front"):
        page._on_custom_message_changed(row, None, "custom_motion_message")
    assert not writes
    page._flush_custom_messages()
    assert started.wait(1)
    try:
        row.text = "Front door"
        page._on_custom_message_changed(row, None, "custom_motion_message")
        assert page.defer_close_for_messages(closed.set)
        assert not closed.is_set()
        assert writes == [{"custom_motion_message": "Front"}]
    finally:
        release.set()
    assert closed.wait(2)
    assert writes[-1] == {"custom_motion_message": "Front door"} and len(writes) == 2
    assert not page.defer_close_for_messages(closed.set)


def test_delete_all_layouts_failure_never_reports_success(monkeypatch):
    page = module.SettingsPage.__new__(module.SettingsPage)
    messages = []
    page._set_live_monitoring_message = messages.append
    page._refresh_main_window = lambda: pytest.fail("Unchanged layouts should not be refreshed")

    def denied(_layouts):
        raise PermissionError("synthetic error")

    monkeypatch.setattr(module.live_layouts, "save_layouts", denied)
    page._on_delete_live_monitoring_layouts_confirmed(None, "delete", module.get_client())
    assert len(messages) == 1 and "Could not save" in messages[0]


@pytest.mark.parametrize("failed", [True, False])
def test_app_quit_waits_for_pending_settings_and_cancels_on_error(
    monkeypatch, messages_page, failed
):
    from halo_gtk import app

    page = messages_page
    closed, errors, writes = [], [], []
    page._pending_messages = {"custom_alarm_message": "New text"}
    page.refresh = lambda: None
    page._show_save_error = errors.append
    monkeypatch.setattr(app, "SettingsWindow", module.SettingsPage)
    monkeypatch.setattr(
        module.threading,
        "Thread",
        lambda *, target, name: SimpleNamespace(start=lambda: writes.append(target)),
    )
    application = SimpleNamespace(
        get_windows=lambda: [page], quit=lambda: closed.append(True), _quitting=False
    )
    application.request_quit = lambda: app.RingApplication.request_quit(application)

    def save(changes):
        assert changes == {"custom_alarm_message": "New text"}
        if failed:
            raise PermissionError

    monkeypatch.setattr(module._config, "update", save)
    application.request_quit()
    assert not application._quitting and not closed and len(writes) == 1
    writes[0]()
    assert bool(errors) == failed
    if failed:
        assert not application._quitting and not closed
        application.request_quit()
    assert application._quitting and closed == [True]


@pytest.mark.parametrize(
    "unreadable",
    [
        "invalid",
        '{"layouts":[null]}',
        '{"layouts":[{"id":"x","size":"small","order":[false],"visible":[],"name":true}]}',
    ],
)
def test_malformed_layout_original_is_preserved(tmp_path, monkeypatch, unreadable):
    path = tmp_path / "layouts.json"
    path.write_text(unreadable)
    monkeypatch.setattr(module.live_layouts, "LAYOUTS_FILE", path)
    module.live_layouts.load_layouts()
    assert module.live_layouts.read_failed()
    with pytest.raises(ValueError):
        module.live_layouts.save_layouts([])
    assert path.read_text() == unreadable


def test_malformed_nickname_original_is_preserved(tmp_path, monkeypatch):
    from halo_gtk import device_names

    path = tmp_path / "names.json"
    original = '{"nicknames":{"1": {"invalid":true}}}'
    path.write_text(original)
    monkeypatch.setattr(device_names, "NICKNAMES_FILE", path)
    assert device_names.get_nickname("1") == "" and device_names.read_failed()
    with pytest.raises(ValueError):
        device_names.set_nickname("1", "new")
    assert path.read_text() == original


def test_favorites_repair_can_finish_a_copy_without_skipping_rows(monkeypatch, tmp_path):
    messages = []
    page = SimpleNamespace(_set_storage_message=messages.append)
    monkeypatch.setattr(module.favorites, "archive_directory", lambda: tmp_path)
    monkeypatch.setattr(module.favorites, "rebuild_index", lambda root: 0)
    monkeypatch.setattr(module.favorites, "request_reconcile", lambda **kwargs: None)
    monkeypatch.setattr(module.GLib, "idle_add", lambda callback, *args: callback(*args))
    monkeypatch.setattr(
        module.threading, "Thread", lambda target, **kwargs: SimpleNamespace(start=target)
    )
    module.SettingsPage._on_repair_favorites_clicked(page)
    assert messages == ["Favorites checked. The index is up to date."]
