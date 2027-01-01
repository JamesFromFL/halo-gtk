"""Main Adw.Application subclass — lifecycle, D-Bus single-instance, startup."""

from __future__ import annotations

import logging
import signal
import threading

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from halo_gtk import (  # noqa: E402
    APP_ID,
    APP_VERSION,
    account_recovery,
    autostart,  # noqa: E402
)
from halo_gtk import config as _config  # noqa: E402
from halo_gtk.settings_window import SettingsWindow  # noqa: E402
from halo_gtk.systray import SystemTray  # noqa: E402
from halo_gtk.window import RingWindow  # noqa: E402

try:
    from gi.repository.GLibUnix import signal_add as _signal_add
except ImportError:
    _signal_add = GLib.unix_signal_add

_log = logging.getLogger(__name__)

_RESTORE_JOIN_TIMEOUT = 1
_RESTORE_RETRY_DELAYS = (5, 15, 45, 120, 300)


def refresh_account_windows(app) -> None:
    """Refresh both windows even when sign-in was launched from Settings."""
    from halo_gtk.ring_client import get_client

    client = get_client()
    if getattr(app, "_tray", None) and client is not None and client.is_authenticated:
        app._restore_notified = False
        app._tray.set_attention()
        app.withdraw_notification("ring-session")
    main = app.get_main_window()
    if main is not None:
        main.refresh()
    for window in getattr(app, "get_windows", lambda: ())():
        if isinstance(window, SettingsWindow):
            window.refresh()


class RingApplication(Adw.Application):
    def __init__(self, *, start_background: bool = False) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._tray = SystemTray(self)
        self._background_hold = False
        self._start_background = start_background
        self._suppress_initial_activate = start_background
        self._quitting = False
        self._restore_thread: threading.Thread | None = None
        self._restore_retry_id = 0
        self._restore_notified = False
        self._restore_retry_attempt = 0
        self._restore_retry_generation: int | None = None
        self._network_handler = 0
        self._termination_source = 0
        self._setup_actions()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _watch_termination(self) -> None:
        def terminate():
            self._termination_source = 0
            self._quitting = True
            self.quit()
            return GLib.SOURCE_REMOVE

        self._termination_source = _signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, terminate)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self._watch_termination()
        from halo_gtk.local_alarm_history import prune_expired_profiles
        from halo_gtk.media_paths import clean_stale_media

        threading.Thread(target=clean_stale_media, daemon=True, name="media-cleanup").start()

        threading.Thread(target=prune_expired_profiles, daemon=True, name="history-expiry").start()
        # Initialise GStreamer for live camera feed playback.
        try:
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst

            Gst.init(None)
        except (ValueError, ImportError):
            pass  # GStreamer not available — live stream will fail gracefully
        # Initialise libnotify so notifications are available before a
        # window is shown (e.g. when running in background/systray mode).
        try:
            gi.require_version("Notify", "0.7")
            from gi.repository import Notify  # type: ignore[attr-defined]

            Notify.init("Halo")
        except (ValueError, ImportError):
            pass  # libnotify not available — graceful degradation
        self._network_handler = Gio.NetworkMonitor.get_default().connect(
            "network-changed", self._on_network_changed
        )
        self._warn_unreadable_settings()
        self.reconcile_autostart()
        self.apply_background_settings()
        if self._start_background:
            self._start_session_restore()

    def _warn_unreadable_settings(self) -> None:
        _config.load()
        if _config.read_failed():
            notice = Gio.Notification.new("Halo couldn’t read your settings")
            notice.set_body(
                "Some alerts may be unavailable. Open Settings to restore your preferences."
            )
            self.send_notification("settings-unreadable", notice)

    def do_activate(self) -> None:
        if self._suppress_initial_activate:
            self._suppress_initial_activate = False
            return
        if self._start_background:
            self._start_background = False
            self.apply_background_settings()
        win = self.get_main_window()
        if win is None:
            win = RingWindow(application=self)
        if token := getattr(self, "_activation_token", None):
            win.set_startup_id(token)
        win.present()
        if self.restore_retry_pending() or account_recovery.cleanup_pending():
            self._show_restore_error()
        else:
            self._start_session_restore()

    def get_main_window(self) -> RingWindow | None:
        for win in self.get_windows():
            if isinstance(win, RingWindow):
                return win
        return None

    def _cancel_restore_retry(self) -> None:
        if self._restore_retry_id:
            GLib.source_remove(self._restore_retry_id)
            self._restore_retry_id = 0
        self._restore_retry_generation = None

    def _on_network_changed(self, _monitor, available: bool) -> None:
        if available and self._restore_retry_id:
            self._start_session_restore()

    def _start_session_restore(self) -> None:
        """Restore one cached session. Delayed retries never outrank user actions."""
        from halo_gtk.ring_client import get_client, session_generation

        expected = self._restore_retry_generation
        self._cancel_restore_retry()
        generation = session_generation()
        if self._quitting or (expected is not None and expected != generation):
            return
        if get_client() is not None or self._restore_thread is not None:
            return
        if account_recovery.cleanup_pending():
            self._show_restore_error()
            return
        self._restore_thread = threading.Thread(
            target=self._restore_session_worker,
            args=(generation,),
            daemon=True,
        )
        self._restore_thread.start()

    def _restore_session_worker(self, generation: int) -> None:
        from halo_gtk.ring_client import (
            init_client_from_cache,
            start_client,
            warm_account_email_cache,
        )

        retry = False

        def retry_later():
            nonlocal retry
            retry = True

        try:
            warm_account_email_cache()
        except Exception as exc:
            _log.debug("Could not warm account email cache: %s", exc)
        if self._quitting:
            return
        client = init_client_from_cache(
            on_retryable_error=retry_later, expected_generation=generation
        )
        restored = client is not None and not self._quitting and start_client(client)
        if not self._quitting:
            # The guarded restore reserves exactly one session generation.
            GLib.idle_add(self._finish_session_restore, restored, generation + 1 if retry else None)

    def _retry_restore(self) -> bool:
        self._restore_retry_id = 0
        self._start_session_restore()
        return GLib.SOURCE_REMOVE

    def _show_restore_error(self) -> bool:
        from halo_gtk.ring_client import get_client

        win = self.get_main_window()
        if self._quitting or get_client() is not None:
            return GLib.SOURCE_REMOVE
        if getattr(self, "_start_background", False) and not (win and win.get_visible()):
            if not getattr(self, "_restore_notified", False):
                message = (
                    "Ring alerts are offline. Retrying automatically."
                    if self.restore_retry_pending()
                    else "Open Halo to restore your Ring sign-in."
                )
                self._tray.set_attention(message)
                notice = Gio.Notification.new("Ring alerts are offline")
                notice.set_body(message)
                self.send_notification("ring-session", notice)
                self._restore_notified = True
        elif win is not None and win.get_visible():
            if account_recovery.cleanup_pending():
                win.show_toast(
                    "Saved sign-in cleanup is incomplete. Automatic sign-in is paused.",
                    button_label="Settings",
                    callback=lambda: self._on_settings(),
                )
            elif self.restore_retry_pending():
                win.show_toast(
                    "Ring alerts are offline. Retrying automatically.",
                    button_label="Retry now",
                    callback=self._start_session_restore,
                )
        return GLib.SOURCE_REMOVE

    def _finish_session_restore(self, restored: bool, retry_generation: int | None = None) -> bool:
        from halo_gtk.ring_client import get_client, session_generation

        self._restore_thread = None
        if self._quitting:
            return GLib.SOURCE_REMOVE
        if restored:
            self._restore_retry_attempt = 0
            refresh_account_windows(self)
        elif retry_generation == session_generation() and get_client() is None:
            self._restore_retry_generation = retry_generation
            delay = _RESTORE_RETRY_DELAYS[self._restore_retry_attempt]
            self._restore_retry_attempt = min(
                self._restore_retry_attempt + 1, len(_RESTORE_RETRY_DELAYS) - 1
            )
            self._restore_retry_id = GLib.timeout_add_seconds(delay, self._retry_restore)
            self._show_restore_error()
        elif account_recovery.cleanup_pending() or getattr(self, "_start_background", False):
            self._show_restore_error()
        return GLib.SOURCE_REMOVE

    def restore_retry_pending(self) -> bool:
        from halo_gtk.ring_client import session_generation

        return self._restore_retry_generation == session_generation()

    def apply_background_settings(self) -> None:
        cfg = _config.load()
        should_hold = bool(cfg.get("background_service", False))
        # An old login entry may still request --background after the user
        # changed settings or a previous desktop entry update was interrupted.
        if self._start_background and not (
            should_hold and cfg.get("autostart_login") and cfg.get("autostart_background")
        ):
            self._start_background = self._suppress_initial_activate = False
        if should_hold and not self._background_hold:
            self.hold()
            self._background_hold = True
        elif not should_hold and self._background_hold:
            self.release()
            self._background_hold = False

        if cfg.get("show_tray_icon", True):
            self._tray.setup()
        else:
            self._tray.shutdown()

    def reconcile_autostart(self) -> None:
        if not autostart.is_supported():
            return
        cfg = _config.load()
        if _config.read_failed():
            return
        try:
            autostart.set_enabled(
                bool(cfg.get("autostart_login", False)),
                background=bool(cfg.get("autostart_background", False)),
            )
        except OSError as exc:
            _log.warning("Could not reconcile login autostart: %s", exc)

    def should_hide_on_close(self) -> bool:
        return bool(_config.load().get("background_service", False))

    def do_shutdown(self) -> None:
        from halo_gtk.intercom_notifications import withdraw_intercom_notifications
        from halo_gtk.notifications import (
            drain_desktop,
            withdraw_alarm_notifications,
            withdraw_camera_notifications,
        )
        from halo_gtk.ring_client import shutdown_client  # avoid circular at top
        from halo_gtk.save_jobs import shutdown as shutdown_saves

        self._quitting = True
        if self._termination_source:
            GLib.source_remove(self._termination_source)
            self._termination_source = 0
        if getattr(self, "_restore_retry_id", 0):
            self._cancel_restore_retry()
        if getattr(self, "_network_handler", 0):
            Gio.NetworkMonitor.get_default().disconnect(self._network_handler)
            self._network_handler = 0
        withdraw_camera_notifications()
        withdraw_alarm_notifications()
        withdraw_intercom_notifications()
        if not shutdown_saves():
            _log.warning("Save worker exceeded the shutdown cleanup allowance")
        win = self.get_main_window()
        if win is not None:
            win.stop_runtime_streams()
        else:
            from halo_gtk.live_sessions import get_live_session_manager

            get_live_session_manager().stop_all()

        shutdown_client()
        restore_thread = self._restore_thread
        if (
            restore_thread is not None
            and restore_thread is not threading.current_thread()
            and restore_thread.is_alive()
        ):
            restore_thread.join(timeout=_RESTORE_JOIN_TIMEOUT)
        drain_desktop()
        self._tray.shutdown()
        Adw.Application.do_shutdown(self)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _setup_actions(self) -> None:
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.request_quit())
        self.add_action(quit_action)
        update_action = Gio.SimpleAction.new("quit-for-update", GLib.VariantType.new("x"))
        update_action.connect("activate", self._quit_for_update)
        self.add_action(update_action)
        from halo_gtk.navigation import ACCELERATORS

        for action, key in ACCELERATORS.items():
            self.set_accels_for_action(action, [key])

        about_action = Gio.SimpleAction.new("about", None)
        about_action.connect("activate", self._on_about)
        self.add_action(about_action)

        settings_action = Gio.SimpleAction.new("settings", None)
        settings_action.connect("activate", self._on_settings)
        self.add_action(settings_action)

    def _on_about(self, *_) -> None:
        dialog = Adw.AboutDialog(
            application_name="Halo",
            application_icon=APP_ID,
            developer_name="JamesFromFL",
            version=APP_VERSION,
            website="https://github.com/JamesFromFL/halo-gtk",
            issue_url="https://github.com/JamesFromFL/halo-gtk/issues",
            license_type=Gtk.License.GPL_3_0,
            copyright="© 2026 JamesFromFL — Unofficial GTK client for Ring home security",
        )
        dialog.add_link("Disclaimers", "about:disclaimers")
        dialog.connect("activate-link", self._on_about_link)
        dialog.present(self.get_active_window())

    def _on_settings(self, *_) -> None:
        main_window = self.get_main_window()
        if main_window is None:
            self.activate()
            main_window = self.get_main_window()

        window = next((win for win in self.get_windows() if isinstance(win, SettingsWindow)), None)
        if window is None:
            window = SettingsWindow(application=self)
        if main_window is not None:
            window.set_transient_for(main_window)
        window.refresh()
        window.present()

    def _quit_for_update(self, _action, parameter) -> None:
        """Defer an installer exit while media writes are still in progress."""
        from halo_gtk.save_jobs import get_manager

        deadline = min(parameter.get_int64(), GLib.get_monotonic_time() + 30_000_000)

        def ready():
            if self._quitting or GLib.get_monotonic_time() >= deadline:
                return GLib.SOURCE_REMOVE
            win = self.get_main_window()
            if get_manager().has_pending() or (win and win.live_screenshot_pending()):
                return GLib.SOURCE_CONTINUE
            self.request_quit()
            return GLib.SOURCE_REMOVE

        if ready():
            GLib.timeout_add(250, ready)

    def request_quit(self) -> None:
        for window in self.get_windows():
            if isinstance(window, SettingsWindow) and window.defer_close_for_messages(
                self.request_quit
            ):
                return
        self._quitting = True
        self.quit()

    def is_quitting(self) -> bool:
        return self._quitting

    def _on_about_link(self, dialog, url: str) -> bool:
        if url != "about:disclaimers":
            return False
        _DISCLAIMERS = (
            "Halo\n\n"
            "An Unofficial GTK Client for Ring Devices\n\n"
            "Project Philosophy & Origin\n\n"
            "This application was born out of a personal need to monitor my home security"
            " directly from my Arch Linux desktop. It is not an official product of Ring"
            " or Amazon, and I am not affiliated with them in any capacity.\n\n"
            "Project Disclaimer\n\n"
            "This is an independent community project provided as-is. Features and"
            " integrations are tested carefully, but Ring service changes may affect"
            " behavior without notice.\n\n"
            "I'm sharing this simply because I found it useful, and I hope other Linux"
            " enthusiasts do too."
        )
        alert = Adw.AlertDialog(heading="Disclaimers", body=_DISCLAIMERS)
        alert.add_response("close", "Close")
        alert.set_default_response("close")
        alert.set_close_response("close")
        alert.present(self.get_active_window())
        return True
