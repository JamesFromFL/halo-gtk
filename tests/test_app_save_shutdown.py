"""Final application shutdown drains save cleanup before stopping its client."""

from types import SimpleNamespace

from halo_gtk import app, notifications, ring_client, save_jobs


def test_app_shutdown_drains_saves_before_stopping_ring_client(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notifications, "drain_desktop", lambda: calls.append("drain"), raising=False
    )
    monkeypatch.setattr(save_jobs, "shutdown", lambda: calls.append("save-cleanup") or True)
    monkeypatch.setattr(ring_client, "shutdown_client", lambda: calls.append("client"))
    monkeypatch.setattr(
        app,
        "Adw",
        SimpleNamespace(
            Application=SimpleNamespace(do_shutdown=lambda _app: calls.append("application"))
        ),
    )
    monkeypatch.setattr(app.GLib, "source_remove", lambda source: calls.append(source))
    instance = SimpleNamespace(
        _termination_source=32,
        _quitting=False,
        _restore_thread=None,
        get_main_window=lambda: SimpleNamespace(
            stop_runtime_streams=lambda: calls.append("streams")
        ),
        _tray=SimpleNamespace(shutdown=lambda: calls.append("tray")),
    )
    app.RingApplication.do_shutdown(instance)
    assert instance._quitting
    assert instance._termination_source == 0
    assert calls == [32, "save-cleanup", "streams", "client", "drain", "tray", "application"]


def test_sigterm_quits_through_application_shutdown(monkeypatch):
    import signal

    calls = []
    instance = SimpleNamespace(_quitting=False, quit=lambda: calls.append("quit"))
    monkeypatch.setattr(
        app,
        "_signal_add",
        lambda priority, sig, callback: calls.append((priority, sig, callback)) or 32,
    )
    app.RingApplication._watch_termination(instance)
    assert instance._termination_source == 32
    priority, sig, callback = calls.pop()
    assert (priority, sig) == (app.GLib.PRIORITY_DEFAULT, signal.SIGTERM)
    assert callback() == app.GLib.SOURCE_REMOVE
    assert instance._quitting
    assert instance._termination_source == 0
    assert calls == ["quit"]
