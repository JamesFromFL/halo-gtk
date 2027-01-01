"""Application settings page."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from functools import partial
from pathlib import Path

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from halo_gtk import (  # noqa: E402
    account_recovery,
    autostart,
    diagnostics,
    favorites,
    live_layouts,
    media_paths,
    notifications,
    privacy,
)
from halo_gtk import config as _config  # noqa: E402
from halo_gtk.ring_client import (  # noqa: E402
    LISTENER_CONNECTED,
    LISTENER_CONNECTING,
    LISTENER_DEGRADED,
    LISTENER_POLLING,
    get_account_email,
    get_client,
    is_ring_grant_rejected,
    listener_state,
    logout_client,
    retry_credential_cleanup,
)
from halo_gtk.ui_feedback import save_preferences  # noqa: E402

_log = logging.getLogger(__name__)

_RING_ACCOUNT_URL = "https://account.ring.com/account/control-center/account-management"


class SettingsPage(Gtk.Box):
    """Adaptive settings browser with category and detail routes."""

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        self._rows: dict[str, Gtk.ListBoxRow] = {}
        self._refreshing = False
        self._pending_messages = {}
        self._file_choosers: set[Gtk.FileChooserNative] = set()
        self._writing_messages = {}
        self._message_timeout = 0
        self._close_after_save = None
        self._account_email_cache: str | None = None
        self._account_email_loading = False
        self._account_email_client = None
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        self._split_view = Adw.NavigationSplitView(
            hexpand=True,
            vexpand=True,
            min_sidebar_width=220,
            max_sidebar_width=280,
            sidebar_width_fraction=0.28,
            show_content=False,
        )
        self._split_view.connect("notify::collapsed", self._on_split_collapsed_changed)
        self._toast_overlay = Adw.ToastOverlay(child=self._split_view)
        self.append(self._toast_overlay)

        sidebar_toolbar = Adw.ToolbarView()
        self._sidebar_header = Adw.HeaderBar(
            title_widget=Adw.WindowTitle(title="Settings"),
            show_end_title_buttons=False,
        )
        sidebar_toolbar.add_top_bar(self._sidebar_header)

        category_scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        self._category_list = Gtk.ListBox(
            css_classes=["navigation-sidebar"],
            selection_mode=Gtk.SelectionMode.SINGLE,
            activate_on_single_click=True,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        self._category_list.connect("row-selected", self._on_category_selected)
        self._category_list.connect("row-activated", self._on_category_activated)
        category_scrolled.set_child(self._category_list)
        sidebar_toolbar.set_content(category_scrolled)
        self._split_view.set_sidebar(
            Adw.NavigationPage(child=sidebar_toolbar, title="Settings"),
        )

        content_toolbar = Adw.ToolbarView()
        self._content_title = Adw.WindowTitle(title="General")
        self._content_header = Adw.HeaderBar(
            title_widget=self._content_title,
            show_back_button=False,
            show_start_title_buttons=False,
        )
        self._back_button = Gtk.Button(
            icon_name="go-previous-symbolic",
            tooltip_text="Back to Settings Categories",
            visible=False,
        )
        self._back_button.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Back to Settings Categories"],
        )
        self._back_button.connect("clicked", self._on_back_clicked)
        self._content_header.pack_start(self._back_button)
        content_toolbar.add_top_bar(self._content_header)

        self._stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            hexpand=True,
            vexpand=True,
        )
        content_toolbar.set_content(self._stack)
        self._split_view.set_content(
            Adw.NavigationPage(child=content_toolbar, title="Settings Detail"),
        )

        self._add_category(
            "general", "General", "preferences-system-symbolic", self._build_general_page()
        )
        self._add_category(
            "live-view", "Live View", "camera-video-symbolic", self._build_live_view_page()
        )
        self._add_category(
            "events", "Events", "document-open-recent-symbolic", self._build_events_page()
        )
        self._add_category("storage", "Storage", "folder-symbolic", self._build_storage_page())
        self._add_category(
            "account", "Account", "avatar-default-symbolic", self._build_account_page()
        )
        self._add_category(
            "advanced", "Advanced", "applications-system-symbolic", self._build_advanced_page()
        )
        self._category_list.select_row(self._rows["general"])

    def _add_category(
        self,
        name: str,
        label: str,
        icon_name: str,
        page: Gtk.Widget,
    ) -> None:
        row = Gtk.ListBoxRow()
        row._settings_page_name = name  # type: ignore[attr-defined]
        row._settings_page_title = label  # type: ignore[attr-defined]
        content = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        content.append(Gtk.Image(icon_name=icon_name))
        content.append(Gtk.Label(label=label, halign=Gtk.Align.START))
        row.set_child(content)
        self._category_list.append(row)
        self._rows[name] = row
        self._stack.add_named(page, name)

    def _build_account_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="Account",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        group = Adw.PreferencesGroup(title="Ring Account")
        page.add(group)

        self._login_status_row = Adw.ActionRow(title="Sign-in Status")
        group.add(self._login_status_row)
        self._push_status_row = Adw.ActionRow(title="Camera Alerts")
        self._alarm_status_row = Adw.ActionRow(title="Ring Alarm")
        group.add(self._push_status_row)
        group.add(self._alarm_status_row)
        self._health_timer = 0
        scrolled.connect("map", self._on_account_mapped)
        scrolled.connect("unmap", self._on_account_unmapped)

        self._account_email_row = Adw.ActionRow(title="Account Email")
        group.add(self._account_email_row)

        self._refresh_session_button = self._add_button_row(
            group,
            "Refresh Ring Connection",
            "Reconnect using the saved Ring session. You may be asked to sign in again if"
            " Ring rejects it.",
            "Refresh",
            self._on_refresh_session_clicked,
        )
        self._add_button_row(
            group,
            "Ring Account Settings",
            "Manage the Ring account in your browser.",
            "Open",
            self._on_open_ring_account_clicked,
        )
        self._logout_button = self._add_button_row(
            group,
            "Log Out",
            "Only signs out on this computer. Remove access in Ring Control Center "
            "under Authorized Client Devices.",
            "Log Out",
            self._on_logout_clicked,
            destructive=True,
        )

        self._account_message_row = Adw.ActionRow(title="Last Action", visible=False)
        group.add(self._account_message_row)

        return scrolled

    def _build_events_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="Events",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        history_group = Adw.PreferencesGroup(title="Event Playback")
        page.add(history_group)
        self._event_history_next_auto_play_switch = self._add_switch_row(
            history_group,
            "Play Next Event Automatically",
            "Play the next visible event when the current recording ends.",
            config_key="event_history_next_auto_play",
        )

        self._add_notification_groups(page)
        return scrolled

    def _build_storage_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="Storage",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        locations_group = Adw.PreferencesGroup(title="Save Locations")
        page.add(locations_group)

        self._snapshot_dir_row = self._add_folder_row(
            locations_group,
            "Snapshot Folder",
            "snapshot_dir",
        )
        self._video_dir_row = self._add_folder_row(
            locations_group,
            "Recording Downloads Folder",
            "video_dir",
        )
        self._add_button_row(
            locations_group,
            "Local Favorites",
            "Browse clips saved by all profiles on this desktop, even while signed out.",
            "Browse",
            self._on_local_favorites_clicked,
        )
        self._add_button_row(
            locations_group,
            "Favorites Archive",
            "Open local clips for the signed-in Ring account.",
            "Open",
            self._on_open_favorites_folder_clicked,
        )
        self._add_button_row(
            locations_group,
            "Repair Favorites",
            "Back up a damaged index and rebuild it from usable entries. All clips stay on disk.",
            "Repair",
            self._on_repair_favorites_clicked,
        )
        self._add_button_row(
            locations_group,
            "Earlier Favorites",
            "Open unassigned clips saved by older versions on this desktop.",
            "Open",
            self._on_open_legacy_favorites_clicked,
        )

        options_group = Adw.PreferencesGroup(title="Saving Behavior")
        page.add(options_group)
        self._camera_subfolders_switch = self._add_switch_row(
            options_group,
            "Create Camera Subfolders",
            "Save media into per-camera folders.",
            self._on_camera_subfolders_toggled,
        )
        self._open_folder_after_save_switch = self._add_switch_row(
            options_group,
            "Open Folder After Saving",
            "Open the destination folder after a snapshot or video is saved.",
            self._on_open_folder_after_save_toggled,
        )
        self._add_button_row(
            options_group,
            "Reset Storage Settings",
            "Restore the default folders and saving behavior.",
            "Reset",
            self._on_reset_directories_clicked,
        )

        local_group = Adw.PreferencesGroup(title="Local Data")
        page.add(local_group)
        self._add_button_row(
            local_group,
            "Clear Preview Cache",
            "Delete cached previews while keeping saved favorites and media.",
            "Clear",
            self._on_clear_preview_cache_clicked,
            destructive=True,
        )
        self._storage_message_row = Adw.ActionRow(title="Last Action", visible=False)
        local_group.add(self._storage_message_row)

        return scrolled

    def _build_general_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="General",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        grid_group = Adw.PreferencesGroup(
            title="Camera Grid",
            description="Shared by Dashboard and Live View.",
        )
        page.add(grid_group)
        self._grid_density_combo = Adw.ComboRow(
            title="Grid Density",
            subtitle="Sets the camera columns used by Small, Medium, and Large.",
            model=Gtk.StringList.new(
                [
                    "Balanced - 4 / 2 / 1",
                    "Dense - 5 / 3 / 2",
                ]
            ),
        )
        self._grid_density_combo.connect("notify::selected", self._on_grid_density_selected)
        grid_group.add(self._grid_density_combo)

        group = Adw.PreferencesGroup(title="Startup and Background")
        page.add(group)

        self._background_switch = self._add_switch_row(
            group,
            "Keep Halo Running in the Background",
            "Keep Halo active after its window is closed.",
            self._on_background_toggled,
        )
        self._autostart_switch = self._add_switch_row(
            group,
            "Launch at Login",
            "Start Halo when you sign in to the computer."
            if autostart.is_supported()
            else "Login startup is unavailable in this Flatpak build.",
            self._on_autostart_toggled,
        )
        self._autostart_background_row, self._autostart_background_switch = self._add_switch_row(
            group,
            "Start Hidden",
            "Launch without opening the Halo window.",
            self._on_autostart_background_toggled,
            indent=True,
        )
        self._tray_switch = self._add_switch_row(
            group,
            "Show Tray Icon",
            "Show Halo in the desktop status area when available.",
            self._on_tray_toggled,
        )

        return scrolled

    def _build_live_view_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="Live View",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        behavior_group = Adw.PreferencesGroup(title="Streaming Behavior")
        page.add(behavior_group)
        self._live_monitoring_autostart_switch = self._add_switch_row(
            behavior_group,
            "Start Streams Automatically",
            "Start the selected live cameras when the Cameras page opens.",
            config_key="live_monitoring_autostart",
        )
        self._live_monitoring_continue_switch = self._add_switch_row(
            behavior_group,
            "Keep Streaming When Leaving the Page",
            "Keep active camera streams running while viewing another page.",
            config_key="live_monitoring_continue_on_page_exit",
        )
        self._live_monitoring_keep_focus_switch = self._add_switch_row(
            behavior_group,
            "Keep Grid Streams Running in Focused View",
            "Keep grid streams active while one camera is focused.",
            config_key="live_monitoring_keep_streams_in_focus",
        )
        self._live_monitoring_unmute_switch = self._add_switch_row(
            behavior_group,
            "Start Unmuted",
            "Begin Live View with monitoring audio enabled.",
            config_key="live_monitoring_unmute_on_start",
        )
        layouts_group = Adw.PreferencesGroup(title="Saved Layouts")
        page.add(layouts_group)
        self._add_button_row(
            layouts_group,
            "Delete All Saved Layouts",
            "Remove every saved Live View camera layout.",
            "Delete",
            self._on_delete_live_monitoring_layouts_clicked,
            destructive=True,
        )
        self._live_monitoring_message_row = Adw.ActionRow(title="Last Action", visible=False)
        layouts_group.add(self._live_monitoring_message_row)

        return scrolled

    def _add_notification_groups(self, page: Adw.PreferencesPage) -> None:
        desktop_group = Adw.PreferencesGroup(title="Desktop Notifications")
        page.add(desktop_group)
        self._add_button_row(
            desktop_group,
            "Notification Rules",
            "Quiet hours, snooze, and preferences for each device.",
            "Configure",
            self._open_notification_rules,
        )

        self._notifications_switch = self._add_switch_row(
            desktop_group,
            "Enable Desktop Notifications",
            "Show Ring event notifications from Halo.",
            self._on_notifications_toggled,
        )
        self._doorbell_notifications_row, self._doorbell_notifications_switch = (
            self._add_switch_row(
                desktop_group,
                "Doorbell Rings",
                None,
                config_key="notify_doorbell",
                indent=True,
            )
        )
        self._motion_notifications_row, self._motion_notifications_switch = self._add_switch_row(
            desktop_group,
            "Motion Events",
            None,
            config_key="notify_motion",
            indent=True,
        )
        self._alarm_notifications_row, self._alarm_notifications_switch = self._add_switch_row(
            desktop_group,
            "Alarm Events",
            "Urgent alert. Do not rely on Halo for emergency monitoring.",
            config_key="notify_alarm",
            indent=True,
        )
        self._alarm_options = []
        for title, subtitle, key in (
            (
                "Alarm Mode Changes",
                "Notify when a live mode or transition change is observed.",
                "notify_alarm_mode",
            ),
            (
                "Alarm Sensor Activity",
                "Contact and motion activity observed while Halo is running.",
                "notify_alarm_sensor",
            ),
            (
                "Alarm Connection Loss",
                "Notify once when panel updates have been unavailable for three minutes.",
                "notify_alarm_connection",
            ),
            (
                "Alarm Device Health",
                "Communication, power, battery, tamper and bypass changes.",
                "notify_alarm_health",
            ),
            (
                "Show Alarm Notification Details",
                "Include location and device names on the desktop and lock screen.",
                "alarm_notification_details",
            ),
        ):
            row, switch = self._add_switch_row(
                desktop_group, title, subtitle, config_key=key, indent=True
            )
            self._alarm_options.append((row, switch, key))

        content_group = Adw.PreferencesGroup(title="Notification Content")
        page.add(content_group)
        self._notification_preview_switch = self._add_switch_row(
            content_group,
            "Preview Images",
            "Include a camera preview when one is available.",
            config_key="notification_preview_images",
        )
        self._notification_summaries_switch = self._add_switch_row(
            content_group,
            "Ring Event Summaries",
            "Use Ring event descriptions when available.",
            config_key="notification_summaries",
        )
        self._custom_notification_messages_switch = self._add_switch_row(
            content_group,
            "Use Custom Messages",
            "Use custom body text for supported notification types.",
            self._on_custom_notification_messages_toggled,
        )
        self._custom_doorbell_message_row = self._add_entry_row(
            content_group,
            "Doorbell Ring",
            "custom_doorbell_message",
        )
        self._custom_motion_message_row = self._add_entry_row(
            content_group,
            "Motion",
            "custom_motion_message",
        )
        self._custom_alarm_message_row = self._add_entry_row(
            content_group,
            "Alarm",
            "custom_alarm_message",
        )
        self._custom_alarm_message_row.set_tooltip_text(
            "Included only when Alarm notification details are enabled."
        )

    def _open_notification_rules(self, *_args) -> None:
        from halo_gtk.notification_preferences import NotificationPreferences

        NotificationPreferences().present(self)

    def _build_advanced_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        page = Adw.PreferencesPage(
            title="Advanced",
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(page)

        experimental_group = Adw.PreferencesGroup(title="Experimental")
        page.add(experimental_group)
        self._live_monitoring_allow_six_switch = self._add_switch_row(
            experimental_group,
            "Allow Six Simultaneous Streams",
            "Experimental. Ring officially supports four desktop streams; reliability may vary.",
            self._on_live_monitoring_allow_six_toggled,
        )

        diagnostics_group = Adw.PreferencesGroup(title="Diagnostics")
        page.add(diagnostics_group)
        self._timing_switch = self._add_switch_row(
            diagnostics_group,
            "Collect Stream Timings",
            "Include per-stream audio and video delays and queue counts in exports. "
            "Turning this off discards the samples.",
            self._on_timing_toggled,
        )
        self._export_button = self._add_button_row(
            diagnostics_group,
            "Export Diagnostics",
            "Review what is included before saving a troubleshooting report.",
            "Export",
            self._on_export_logs_clicked,
        )
        self._add_button_row(
            diagnostics_group,
            "Clear Debug Logs",
            "Clear Halo debug logs and any in-memory stream timings.",
            "Clear",
            self._on_clear_debug_log_clicked,
            destructive=True,
        )

        settings_group = Adw.PreferencesGroup(title="Reset")
        page.add(settings_group)
        self._add_button_row(
            settings_group,
            "Reset App Settings",
            "Restore defaults without removing the Ring session or saved media.",
            "Reset",
            self._on_reset_settings_clicked,
            destructive=True,
        )

        self._advanced_message_row = Adw.ActionRow(title="Last Action", visible=False)
        settings_group.add(self._advanced_message_row)

        return scrolled

    def _add_switch_row(
        self,
        group,
        title: str,
        subtitle: str | None,
        callback=None,
        *,
        config_key: str | None = None,
        indent: bool = False,
    ):
        row = Adw.ActionRow(title=title, subtitle=subtitle or "")
        if indent:
            row.set_margin_start(24)
        switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        row.add_suffix(switch)
        row.set_activatable_widget(switch)
        group.add(row)
        # A pure on/off setting just needs its config key; richer toggles (master
        # switches, ones with side effects) still pass an explicit callback.
        if callback is None and config_key is not None:
            callback = partial(self._save_switch_setting, config_key=config_key)
        switch.connect("notify::active", callback)
        return (row, switch) if indent else switch

    def _add_folder_row(self, group, title: str, config_key: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title)
        button = Gtk.Button(label="Choose", valign=Gtk.Align.CENTER)
        row.add_suffix(button)
        row.set_activatable_widget(button)
        group.add(row)
        button.connect("clicked", self._on_choose_folder_clicked, config_key)
        return row

    def _add_entry_row(self, group, title: str, config_key: str) -> Adw.EntryRow:
        row = Adw.EntryRow(title=title, show_apply_button=True)
        row.set_margin_start(24)
        group.add(row)
        row.connect("notify::text", self._on_custom_message_changed, config_key)
        row.connect("apply", self._flush_custom_messages)
        return row

    def _add_button_row(
        self,
        group,
        title: str,
        subtitle: str,
        button_label: str,
        callback,
        *,
        destructive: bool = False,
    ) -> Gtk.Button:
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        button = Gtk.Button(label=button_label, valign=Gtk.Align.CENTER)
        if destructive:
            button.add_css_class("destructive-action")
        row.add_suffix(button)
        row.set_activatable_widget(button)
        group.add(row)
        button.connect("clicked", callback)
        return button

    def refresh(self) -> None:
        self._refreshing = True
        cfg = _config.load()
        try:
            self._refresh_account()
            background_enabled = cfg.get("background_service", False)
            self._set_switch_active(self._background_switch, background_enabled)
            autostart_enabled = autostart.is_enabled()
            self._autostart_switch.set_sensitive(autostart.is_supported())
            self._set_switch_active(
                self._autostart_switch,
                autostart_enabled,
            )
            self._autostart_background_row.set_visible(
                bool(background_enabled and autostart_enabled)
            )
            self._set_switch_active(
                self._autostart_background_switch,
                cfg.get("autostart_background", False),
            )
            self._set_switch_active(self._tray_switch, cfg.get("show_tray_icon", True))
            self._grid_density_combo.set_selected(
                1 if cfg.get("camera_grid_density_preset") == "dense" else 0
            )
            self._refresh_live_monitoring(cfg)
            self._refresh_playback(cfg)
            self._refresh_directories(cfg)
            self._refresh_notifications({**cfg, **self._writing_messages, **self._pending_messages})
            self._set_switch_active(self._timing_switch, diagnostics.timings.enabled)
        finally:
            self._refreshing = False

    def _set_switch_active(self, switch: Gtk.Switch, active: bool) -> None:
        switch.set_active(bool(active))

    def _on_account_mapped(self, *_args):
        self._update_connection_health()
        if not self._health_timer:
            self._health_timer = GLib.timeout_add_seconds(2, self._update_connection_health)

    def _on_account_unmapped(self, *_args):
        if self._health_timer:
            GLib.source_remove(self._health_timer)
            self._health_timer = 0

    def _update_connection_health(self) -> bool:
        client = get_client()
        if client is None or not client.is_authenticated:
            push = alarm = "Offline"
        else:
            state = listener_state()
            if state == LISTENER_POLLING:
                push = (
                    "Push notifications are unavailable. Halo checks periodically for active "
                    "camera alerts. Some alerts may arrive late or be missed."
                )
            else:
                status = {
                    LISTENER_CONNECTED: "Connected",
                    LISTENER_CONNECTING: "Connecting…",
                    LISTENER_DEGRADED: "Delivery unconfirmed",
                }.get(state, "Offline")
                push = f"{status} · {account_recovery.last_connection_label()}"
            alarm = client.get_alarm_snapshot().status.value.replace("-", " ").capitalize()
        self._push_status_row.set_subtitle(GLib.markup_escape_text(push))
        self._alarm_status_row.set_subtitle(alarm)
        return GLib.SOURCE_CONTINUE

    def _refresh_account(self) -> None:
        client = get_client()
        if client is not self._account_email_client:
            self._account_email_client = client
            self._account_email_cache = None
            self._account_email_loading = False
        logged_in = client is not None and client.is_authenticated
        cleanup = not logged_in and account_recovery.cleanup_pending()
        status = "Logged in" if logged_in else "Not logged in"
        if cleanup:
            status = "Saved sign-in cleanup incomplete. Retry after unlocking your keyring."
        elif not logged_in:
            app = Gtk.Application.get_default()
            if getattr(app, "restore_retry_pending", lambda: False)():
                status = "Ring alerts are offline. Retrying sign-in automatically."
        self._login_status_row.set_subtitle(status)
        self._update_connection_health()
        self._refresh_session_button.set_sensitive(logged_in)
        self._logout_button.set_label("Retry cleanup" if cleanup else "Log Out")
        self._logout_button.set_sensitive(logged_in or cleanup)

        if not logged_in:
            self._account_email_cache = None
            self._account_email_loading = False
            self._account_email_row.set_subtitle("Not logged in")
            return

        if self._account_email_cache is not None:
            self._account_email_row.set_subtitle(GLib.markup_escape_text(self._account_email_cache))
            return

        self._account_email_row.set_subtitle("Loading...")
        if not self._account_email_loading:
            self._account_email_loading = True
            threading.Thread(target=self._load_account_email, args=(client,), daemon=True).start()

    def _load_account_email(self, client) -> None:
        try:
            account_email = get_account_email()
        except Exception as exc:
            _log.warning("Failed to load Ring account email: %s", exc)
            account_email = None
        GLib.idle_add(self._finish_load_account_email, account_email, client)

    def _finish_load_account_email(self, account_email: str | None, expected_client) -> bool:
        if expected_client is not self._account_email_client or get_client() is not expected_client:
            return GLib.SOURCE_REMOVE
        self._account_email_loading = False
        client = get_client()
        if client is None or not client.is_authenticated:
            self._account_email_cache = None
            self._account_email_row.set_subtitle("Not logged in")
            return GLib.SOURCE_REMOVE

        self._account_email_cache = account_email
        self._account_email_row.set_subtitle(
            GLib.markup_escape_text(account_email or "Not available")
        )
        return GLib.SOURCE_REMOVE

    def _refresh_directories(self, cfg: dict) -> None:
        self._snapshot_dir_row.set_subtitle(
            GLib.markup_escape_text(self._display_path(cfg["snapshot_dir"]))
        )
        self._video_dir_row.set_subtitle(
            GLib.markup_escape_text(self._display_path(cfg["video_dir"]))
        )
        self._set_switch_active(
            self._camera_subfolders_switch,
            cfg.get("create_camera_subfolders", False),
        )
        self._set_switch_active(
            self._open_folder_after_save_switch,
            cfg.get("open_folder_after_save", False),
        )

    def _refresh_live_monitoring(self, cfg: dict) -> None:
        self._set_switch_active(
            self._live_monitoring_autostart_switch,
            cfg.get("live_monitoring_autostart", False),
        )
        self._set_switch_active(
            self._live_monitoring_continue_switch,
            cfg.get("live_monitoring_continue_on_page_exit", False),
        )
        self._set_switch_active(
            self._live_monitoring_keep_focus_switch,
            cfg.get("live_monitoring_keep_streams_in_focus", False),
        )
        self._set_switch_active(
            self._live_monitoring_unmute_switch,
            cfg.get("live_monitoring_unmute_on_start", False),
        )
        self._set_switch_active(
            self._live_monitoring_allow_six_switch,
            cfg.get("live_monitoring_allow_six_streams", False),
        )

    def _refresh_playback(self, cfg: dict) -> None:
        self._set_switch_active(
            self._event_history_next_auto_play_switch,
            cfg.get("event_history_next_auto_play", False),
        )

    def _refresh_notifications(self, cfg: dict) -> None:
        notifications_enabled = cfg.get("show_notifications", True)
        custom_messages_enabled = cfg.get("custom_notification_messages", False)

        self._set_switch_active(self._notifications_switch, notifications_enabled)
        self._doorbell_notifications_row.set_visible(notifications_enabled)
        self._motion_notifications_row.set_visible(notifications_enabled)
        self._alarm_notifications_row.set_visible(notifications_enabled)
        for row, switch, key in getattr(self, "_alarm_options", ()):
            row.set_visible(notifications_enabled and cfg.get("notify_alarm", True))
            self._set_switch_active(switch, cfg.get(key, False))
        self._set_switch_active(
            self._doorbell_notifications_switch,
            cfg.get("notify_doorbell", True),
        )
        self._set_switch_active(
            self._motion_notifications_switch,
            cfg.get("notify_motion", True),
        )
        self._set_switch_active(
            self._alarm_notifications_switch,
            cfg.get("notify_alarm", True),
        )
        self._set_switch_active(
            self._notification_preview_switch,
            cfg.get("notification_preview_images", True),
        )
        self._set_switch_active(
            self._notification_summaries_switch,
            cfg.get("notification_summaries", True),
        )
        self._set_switch_active(
            self._custom_notification_messages_switch,
            custom_messages_enabled,
        )
        self._custom_doorbell_message_row.set_visible(custom_messages_enabled)
        self._custom_motion_message_row.set_visible(custom_messages_enabled)
        self._custom_alarm_message_row.set_visible(custom_messages_enabled)
        self._custom_doorbell_message_row.set_text(cfg.get("custom_doorbell_message", ""))
        self._custom_motion_message_row.set_text(cfg.get("custom_motion_message", ""))
        self._custom_alarm_message_row.set_text(cfg.get("custom_alarm_message", ""))

    def _display_path(self, path: str) -> str:
        text = str(path)
        home = str(GLib.get_home_dir())
        return "~" + text[len(home) :] if text == home or text.startswith(home + "/") else text

    def _on_category_selected(self, _list_box, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        name = getattr(row, "_settings_page_name", None)
        if name is not None:
            self._stack.set_visible_child_name(name)

        title = getattr(row, "_settings_page_title", None)
        if title is not None:
            self._content_title.set_title(title)

    def _on_category_activated(self, list_box: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        self._on_category_selected(list_box, row)
        self._split_view.set_show_content(True)

    def _on_back_clicked(self, _button: Gtk.Button) -> None:
        self._split_view.set_show_content(False)
        self._category_list.grab_focus()

    def _on_split_collapsed_changed(self, split_view: Adw.NavigationSplitView, _pspec) -> None:
        collapsed = split_view.get_collapsed()
        self._back_button.set_visible(collapsed)
        self._sidebar_header.set_show_end_title_buttons(collapsed)

    @property
    def split_view(self) -> Adw.NavigationSplitView:
        """Return the adaptive container for window breakpoint wiring."""
        return self._split_view

    def _on_background_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        previous = dict(cfg)
        enabled = switch.get_active()
        cfg["background_service"] = enabled
        if not enabled:
            cfg["autostart_background"] = False
        if autostart.is_supported() and autostart.is_enabled():
            if not self._save_autostart_config(cfg, previous):
                return
        elif not self._save_config(cfg, "background_service", "autostart_background"):
            return
        self.refresh()
        self._apply_app_settings()

    def _on_autostart_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        if not autostart.is_supported():
            self.refresh()
            return
        enabled = switch.get_active()
        cfg = _config.load()
        previous = dict(cfg)
        cfg["autostart_login"] = enabled
        if not enabled:
            cfg["autostart_background"] = False
        if not self._save_autostart_config(cfg, previous):
            return
        self.refresh()
        self._apply_app_settings()

    def _on_autostart_background_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        if not autostart.is_supported():
            self.refresh()
            return
        enabled = switch.get_active()
        cfg = _config.load()
        previous = dict(cfg)
        cfg["autostart_background"] = enabled
        if enabled:
            cfg["autostart_login"] = True
            cfg["background_service"] = True
        if not self._save_autostart_config(cfg, previous):
            return
        self.refresh()
        self._apply_app_settings()

    def _on_tray_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        cfg["show_tray_icon"] = switch.get_active()
        if not self._save_config(cfg, "show_tray_icon"):
            return
        self._apply_app_settings()

    def _on_grid_density_selected(self, combo: Adw.ComboRow, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        cfg["camera_grid_density_preset"] = "dense" if combo.get_selected() == 1 else "balanced"
        if not self._save_config(cfg, "camera_grid_density_preset"):
            return
        self._refresh_main_window(preferences=True)

    def _on_live_monitoring_allow_six_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        if self._save_bool_setting("live_monitoring_allow_six_streams", switch):
            self._refresh_main_window(preferences=True)

    def _on_notifications_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._save_bool_setting("show_notifications", switch):
            self.refresh()

    def _on_custom_notification_messages_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        cfg["custom_notification_messages"] = switch.get_active()
        if not self._save_config(cfg, "custom_notification_messages"):
            return
        self.refresh()

    def _on_custom_message_changed(self, row: Adw.EntryRow, _pspec, config_key: str) -> None:
        if self._refreshing:
            return
        self._pending_messages[config_key] = row.get_text()
        self._cancel_message_timeout()
        self._message_timeout = GLib.timeout_add(500, self._message_timeout_elapsed)

    def _cancel_message_timeout(self):
        if self._message_timeout:
            GLib.source_remove(self._message_timeout)
            self._message_timeout = 0

    def _message_timeout_elapsed(self):
        self._message_timeout = 0
        self._flush_custom_messages()
        return GLib.SOURCE_REMOVE

    def defer_close_for_messages(self, close):
        if not self._pending_messages and not self._writing_messages:
            return False
        self._close_after_save = close
        self._flush_custom_messages()
        return True

    def _flush_custom_messages(self, *_args):
        self._cancel_message_timeout()
        if self._writing_messages or not self._pending_messages:
            return
        changes, self._pending_messages = self._pending_messages, {}
        self._writing_messages = changes

        def write():
            errors = []
            save_preferences(
                lambda: _config.update(changes), errors.append, subject="notification text"
            )
            GLib.idle_add(self._finish_custom_messages, errors)

        try:
            threading.Thread(target=write, name="halo-notification-settings").start()
        except RuntimeError:
            self._finish_custom_messages(["Could not start saving notification text."])

    def _finish_custom_messages(self, errors):
        self._writing_messages = {}
        if errors:
            self._close_after_save = None
            self.refresh()
            self._show_save_error(errors[0])
        if self._pending_messages and not self._message_timeout:
            self._flush_custom_messages()
        elif self._close_after_save is not None and not self._pending_messages:
            close, self._close_after_save = self._close_after_save, None
            close()
        return GLib.SOURCE_REMOVE

    def _save_switch_setting(self, switch: Gtk.Switch, _pspec, *, config_key: str) -> None:
        self._save_bool_setting(config_key, switch)

    def _save_bool_setting(self, config_key: str, switch: Gtk.Switch) -> bool:
        if self._refreshing:
            return False
        cfg = _config.load()
        cfg[config_key] = switch.get_active()
        saved = self._save_config(cfg, config_key)
        if saved and config_key in {
            "show_notifications",
            "notify_doorbell",
            "notify_motion",
            "notification_preview_images",
            "notification_summaries",
        }:
            notifications.apply_camera_notification_preferences(cfg)
        return saved

    def _save_config(self, cfg: dict, *keys: str) -> bool:
        """Merge only this edit so a concurrent background save survives."""
        changes = {key: cfg[key] for key in keys}
        if "_profile" in cfg:
            changes["_profile"] = cfg["_profile"]
        return save_preferences(
            lambda: _config.update(changes), self._show_save_error, restore=self.refresh
        )

    def _show_save_error(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast.new(message))

    def _save_autostart_config(self, cfg: dict, previous: dict) -> bool:
        enabled_before = autostart.is_enabled()
        try:
            autostart.set_enabled(cfg["autostart_login"], background=cfg["autostart_background"])
        except Exception as exc:
            _log.warning("Failed to update login startup: %s", exc)
            self.refresh()
            self._show_save_error(
                "Halo kept your custom login entry. Review it before enabling Launch at Login."
                if isinstance(exc, FileExistsError)
                else "Could not update login startup. Check folder permissions and try again."
            )
            return False
        if self._save_config(cfg, *(key for key in cfg if cfg[key] != previous.get(key))):
            return True
        try:
            autostart.set_enabled(enabled_before, background=previous["autostart_background"])
        except Exception as exc:
            _log.warning("Failed to restore login startup: %s", exc)
            self._show_save_error(
                "Settings were not saved and login startup could not be restored. "
                "Check its setting before signing out."
            )
        self.refresh()
        return False

    def _show_file_chooser(self, dialog, callback, argument) -> None:
        # Without a portal the native fallback needs a live Python owner.
        self._file_choosers.add(dialog)

        def respond(chooser, response, value):
            self._file_choosers.discard(chooser)
            try:
                callback(chooser, response, value)
            finally:
                chooser.destroy()

        dialog.connect("response", respond, argument)
        dialog.show()

    def _on_choose_folder_clicked(self, _button: Gtk.Button, config_key: str) -> None:
        cfg = _config.load()
        dialog = Gtk.FileChooserNative(
            title="Choose Folder",
            transient_for=self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
            accept_label="Select",
            cancel_label="Cancel",
        )
        current = Gio.File.new_for_path(str(cfg[config_key]))
        dialog.set_current_folder(current)
        self._show_file_chooser(dialog, self._on_folder_dialog_response, config_key)

    def _on_folder_dialog_response(
        self,
        dialog: Gtk.FileChooserNative,
        response: int,
        config_key: str,
    ) -> None:
        if response == Gtk.ResponseType.ACCEPT:
            folder = dialog.get_file()
            path = folder.get_path() if folder is not None else None
            if path:
                cfg = _config.load()
                cfg[config_key] = path
                if self._save_config(cfg, config_key):
                    self.refresh()

    def _on_camera_subfolders_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        cfg["create_camera_subfolders"] = switch.get_active()
        self._save_config(cfg, "create_camera_subfolders")

    def _on_open_folder_after_save_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        if self._refreshing:
            return
        cfg = _config.load()
        cfg["open_folder_after_save"] = switch.get_active()
        self._save_config(cfg, "open_folder_after_save")

    def _on_local_favorites_clicked(self, *_args) -> None:
        from halo_gtk.local_favorites import LocalFavoritesDialog

        LocalFavoritesDialog().present(self)

    def _on_open_favorites_folder_clicked(self, *_args) -> None:
        directory = favorites.archive_directory()
        if directory is None:
            self._set_storage_message("Sign in again to open account-specific Favorites.")
            return
        self._open_archive_folder(directory)

    def _on_repair_favorites_clicked(self, *_args) -> None:
        directory = favorites.archive_directory()
        if directory is None:
            self._set_storage_message("Sign in again to repair account-specific Favorites.")
            return

        def finish(message):
            if directory == favorites.archive_directory():
                self._set_storage_message(message)
                favorites.request_reconcile(force=True)
            return GLib.SOURCE_REMOVE

        def rebuild():
            try:
                skipped = favorites.rebuild_index(directory)
            except OSError:
                message = "Could not rebuild Favorites. Check the archive folder."
            else:
                message = (
                    "Favorites repaired. The previous index is in the archive folder."
                    if skipped
                    else "Favorites checked. The index is up to date."
                )
            GLib.idle_add(finish, message)

        threading.Thread(target=rebuild, name="halo-rebuild-favorites", daemon=True).start()

    def _on_open_legacy_favorites_clicked(self, *_args) -> None:
        self._open_archive_folder(favorites.FAVORITE_VIDEOS_DIR)

    def _open_archive_folder(self, directory: Path) -> None:
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            media_paths.open_folder(directory)
        except (OSError, GLib.Error):
            self._set_storage_message("Could not open the Favorites folder.")

    def _on_reset_directories_clicked(self, *_args) -> None:
        cfg = _config.load()
        cfg["snapshot_dir"] = str(media_paths.DEFAULT_SNAPSHOT_DIR)
        cfg["video_dir"] = str(media_paths.DEFAULT_VIDEO_DIR)
        cfg["create_camera_subfolders"] = False
        cfg["open_folder_after_save"] = False
        if self._save_config(
            cfg, "snapshot_dir", "video_dir", "create_camera_subfolders", "open_folder_after_save"
        ):
            self.refresh()

    def _on_delete_live_monitoring_layouts_clicked(self, *_args) -> None:
        dialog = Adw.AlertDialog(
            heading="Delete all saved Live View layouts?",
            body="This removes the current profile’s custom camera layouts. "
            "An unreadable layout file will be moved aside for recovery.",
        )
        dialog.add_response("cancel", "No")
        dialog.add_response("delete", "Yes")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_delete_live_monitoring_layouts_confirmed, get_client())
        dialog.present(self)

    def _on_delete_live_monitoring_layouts_confirmed(self, _dialog, response: str, owner) -> None:
        if response != "delete" or owner is not get_client():
            return
        if not save_preferences(
            live_layouts.delete_all_layouts,
            self._set_live_monitoring_message,
            subject="camera layouts",
        ):
            return
        self._set_live_monitoring_message("Deleted all saved custom layouts.")
        self._refresh_main_window(preferences=True)

    def _set_live_monitoring_message(self, message: str) -> None:
        self._live_monitoring_message_row.set_subtitle(GLib.markup_escape_text(message))
        self._live_monitoring_message_row.set_visible(True)

    def _on_clear_preview_cache_clicked(self, *_args) -> None:
        self._confirm_destructive_action(
            "Clear cached previews?",
            "This removes saved thumbnails and the images on Overview and Cameras. "
            "Allowed previews return on the next refresh. Your recordings stay saved.",
            self._clear_preview_cache,
        )

    def _on_clear_debug_log_clicked(self, *_args) -> None:
        self._confirm_destructive_action(
            "Clear debug log?",
            "This clears Halo debug logs stored on this computer.",
            self._clear_debug_log,
        )

    def _confirm_destructive_action(self, heading: str, body: str, callback) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("clear", "Clear")
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_destructive_action_confirmed, callback)
        dialog.present(self)

    def _on_destructive_action_confirmed(self, _dialog, response: str, callback) -> None:
        if response == "clear":
            callback()

    def _clear_preview_cache(self) -> None:
        try:
            app = Gtk.Application.get_default()
            if app:
                for window in app.get_windows():
                    if clear := getattr(window, "clear_cached_previews", None):
                        clear()
            privacy.clear_preview_cache()
        except Exception as exc:
            _log.warning("Failed to clear cached previews: %s", exc)
            self._set_storage_message(f"Could not clear cached previews: {exc}")
            return

        self._set_storage_message("Cleared cached thumbnails and previews.")

    def _on_timing_toggled(self, switch, _pspec) -> None:
        if not self._refreshing:
            diagnostics.timings.set_enabled(switch.get_active())

    def _clear_debug_log(self) -> None:
        try:
            touched = privacy.clear_debug_logs()
            diagnostics.timings.clear()
        except Exception as exc:
            _log.warning("Failed to clear debug logs: %s", exc)
            self._set_advanced_message(f"Could not clear debug logs: {exc}")
            return

        if touched:
            self._set_advanced_message("Cleared debug logs.")
        else:
            self._set_advanced_message("No debug logs found.")

    def _set_storage_message(self, message: str) -> None:
        self._storage_message_row.set_subtitle(GLib.markup_escape_text(message))
        self._storage_message_row.set_visible(True)

    def _on_export_logs_clicked(self, *_args) -> None:
        review = Adw.AlertDialog(
            heading="Export diagnostics?",
            body="Includes app and platform versions, build information, and any enabled "
            "timing summaries. You can add counts by log level. Camera names, messages, "
            "URLs and recordings are excluded.",
        )
        review.add_response("cancel", "Cancel")
        review.add_response("counts", "Include Counts")
        review.add_response("summary", "Summary Only")
        review.set_default_response("summary")
        review.set_close_response("cancel")
        review.connect("response", self._choose_export_path)
        review.present(self)

    def _choose_export_path(self, _review, choice):
        if choice not in {"summary", "counts"}:
            return
        dialog = Gtk.FileChooserNative(
            title="Export Diagnostics",
            transient_for=self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            action=Gtk.FileChooserAction.SAVE,
            accept_label="Export",
            cancel_label="Cancel",
        )
        dialog.set_current_name(f"halo-gtk-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.zip")
        self._show_file_chooser(dialog, self._on_export_logs_response, choice == "counts")

    def _on_export_logs_response(self, dialog, response, include_counts=False):
        file = dialog.get_file() if response == Gtk.ResponseType.ACCEPT else None
        path = Path(file.get_path()) if file is not None and file.get_path() else None
        if response != Gtk.ResponseType.ACCEPT:
            return
        if not path or path.suffix.lower() != ".zip":
            self._set_advanced_message("Choose a local filename ending in .zip.")
            return
        self._export_button.set_sensitive(False)
        self._set_advanced_message("Exporting diagnostics…")

        def publish():
            try:
                diagnostics.export_debug_logs(path, include_counts=include_counts)
            except Exception as exc:
                _log.warning("Diagnostic export failed (%s)", type(exc).__name__)
                GLib.idle_add(self._finish_export, None)
            else:
                GLib.idle_add(self._finish_export, path)

        threading.Thread(target=publish, daemon=True).start()

    def _finish_export(self, path):
        self._export_button.set_sensitive(True)
        self._set_advanced_message(
            f"Exported diagnostics to {self._display_path(str(path))}."
            if path
            else "Could not export diagnostics. Check disk space and folder permissions."
        )
        return GLib.SOURCE_REMOVE

    def _on_reset_settings_clicked(self, *_args) -> None:
        dialog = Adw.AlertDialog(
            heading="Reset settings?",
            body=(
                "This restores defaults for all accounts on this desktop, including camera "
                "selections and notification rules. Saved Ring sessions and media stay in place."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("reset", "Reset")
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_reset_settings_confirmed)
        dialog.present(self)

    def _on_reset_settings_confirmed(self, _dialog, response: str) -> None:
        if response != "reset":
            return
        if self._writing_messages:
            self._show_save_error(
                "Wait for notification text to finish saving, then reset settings."
            )
            return
        self._cancel_message_timeout()
        self._pending_messages.clear()

        try:
            _config.reset()
            diagnostics.timings.set_enabled(False)
        except Exception as exc:
            _log.warning("Failed to reset settings: %s", exc)
            self._set_advanced_message(f"Could not reset settings: {exc}")
            return

        startup_error = False
        try:
            autostart.set_enabled(False)
        except Exception as exc:
            _log.warning("Failed to disable autostart after settings reset: %s", exc)
            startup_error = True

        self.refresh()
        self._apply_app_settings()
        self._refresh_main_window(preferences=True)
        self._set_advanced_message(
            "Settings reset, but login startup could not be disabled. Check its permissions."
            if startup_error
            else "Settings reset to defaults."
        )

    def _set_advanced_message(self, message: str) -> None:
        self._advanced_message_row.set_subtitle(GLib.markup_escape_text(message))
        self._advanced_message_row.set_visible(True)

    def _on_refresh_session_clicked(self, *_args) -> None:
        client = get_client()
        if client is None or not client.is_authenticated:
            self._set_account_message("Not signed in to Ring.")
            self.refresh()
            return

        self._set_account_buttons_sensitive(False)
        self._set_account_message("Refreshing Ring session...")
        threading.Thread(target=self._refresh_session, args=(client,), daemon=True).start()

    def _refresh_session(self, client) -> None:
        try:
            client.refresh_session_token()
        except Exception as exc:
            if is_ring_grant_rejected(exc):
                GLib.idle_add(
                    self._begin_rejected_session_logout,
                    client,
                )
            else:
                _log.warning("Failed to refresh Ring session: %s", exc)
                GLib.idle_add(
                    self._finish_refresh_session,
                    False,
                    "Could not refresh the Ring session. Check your connection and try again.",
                    False,
                )
        else:
            GLib.idle_add(self._finish_refresh_session, True, "Ring session refreshed.", False)

    def _begin_rejected_session_logout(self, client) -> bool:
        """Stop GTK media first, then clear the rejected client off the main thread."""
        if get_client() is not client:
            return self._finish_refresh_session(
                False,
                "The Ring session changed while it was being refreshed.",
                False,
            )
        self._stop_main_window_runtime_streams()
        threading.Thread(
            target=self._rejected_session_logout_worker,
            args=(client,),
            daemon=True,
        ).start()
        return GLib.SOURCE_REMOVE

    def _rejected_session_logout_worker(self, client) -> None:
        error: str | None = None
        logged_out = False
        try:
            logged_out = logout_client(expected_client=client)
        except Exception as exc:
            _log.warning("Failed to clear rejected Ring session: %s", exc)
            error = "Local credentials could not be cleared. Check your secret service."
        GLib.idle_add(self._finish_rejected_session_logout, logged_out, error)

    def _finish_rejected_session_logout(
        self,
        logged_out: bool,
        error: str | None,
    ) -> bool:
        if not logged_out and error is None:
            return self._finish_refresh_session(
                False,
                "The Ring session changed while it was being refreshed.",
                False,
            )
        message = "Ring rejected the saved session. Sign in again to continue."
        if error is not None:
            message = f"Ring rejected the saved session, but local sign-out failed: {error}"
        return self._finish_refresh_session(False, message, error is None)

    def _finish_refresh_session(
        self,
        success: bool,
        message: str,
        prompt_sign_in: bool,
    ) -> bool:
        self._set_account_message(message)
        self._set_account_buttons_sensitive(True)
        self.refresh()
        self._refresh_main_window()
        if not success and prompt_sign_in:
            self._show_sign_in_dialog()
        return GLib.SOURCE_REMOVE

    def _on_open_ring_account_clicked(self, *_args) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(_RING_ACCOUNT_URL, None)
            self._set_account_message("Opened Ring Account Control Center in your browser.")
        except Exception as exc:
            _log.warning("Failed to open Ring Account Control Center: %s", exc)
            self._set_account_message(f"Could not open browser: {exc}")

    def _on_logout_clicked(self, *_args) -> None:
        dialog = Adw.AlertDialog(
            heading="Log out of Ring?",
            body="Halo will stop live streams and alerts and clear the saved Ring session. "
            "Local Favorites and settings stay on this desktop.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("logout", "Log Out")
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_logout_confirmed, get_client())
        dialog.present(self)

    def _on_logout_confirmed(self, _dialog, response, owner) -> None:
        if response != "logout" or owner is not get_client():
            return
        # logout_client() tears down the asyncio loop + FCM listener and can block
        # for several seconds; run it off the GTK main thread so the UI never freezes.
        self._set_account_buttons_sensitive(False)
        if get_client() is None and account_recovery.cleanup_pending():
            self._set_account_message("Clearing saved sign-in...")
            threading.Thread(target=self._logout_worker, args=(True,), daemon=True).start()
            return
        self._set_account_message("Logging out of Ring...")
        self._stop_main_window_runtime_streams()
        threading.Thread(target=self._logout_worker, args=(False, owner), daemon=True).start()

    def _logout_worker(self, retry_cleanup: bool = False, owner=None) -> None:
        error: str | None = None
        try:
            if retry_cleanup:
                retry_credential_cleanup()
            else:
                logout_client(expected_client=owner)
        except Exception as exc:
            _log.warning("Failed to log out of Ring: %s", exc)
            error = "Check that your secret service is available, then try again."
        GLib.idle_add(self._finish_logout, error)

    def _finish_logout(self, error: str | None) -> bool:
        self._set_account_buttons_sensitive(True)
        if error is not None:
            self._set_account_message(
                f"Logged out of Ring, but local credentials could not be cleared: {error}"
            )
        else:
            self._set_account_message(
                "Signed out on this computer. Manage device access in Ring Control Center."
            )
        self._account_email_cache = None
        self._account_email_loading = False
        self.refresh()
        self._refresh_main_window()
        return GLib.SOURCE_REMOVE

    def _set_account_buttons_sensitive(self, sensitive: bool) -> None:
        self._refresh_session_button.set_sensitive(sensitive)
        self._logout_button.set_sensitive(sensitive)

    def _set_account_message(self, message: str) -> None:
        self._account_message_row.set_subtitle(GLib.markup_escape_text(message))
        self._account_message_row.set_visible(True)

    def _refresh_main_window(self, *, preferences=False) -> None:
        app = Gtk.Application.get_default()
        if app is None:
            return
        for win in app.get_windows():
            if win is self.get_root():
                continue
            if preferences:
                if hasattr(win, "refresh_camera_settings"):
                    win.refresh_camera_settings()
                continue
            if hasattr(win, "refresh"):
                win.refresh()
            if hasattr(win, "enforce_live_monitoring_limits"):
                win.enforce_live_monitoring_limits()

    def _stop_main_window_runtime_streams(self) -> None:
        """Synchronously detach GTK media before a worker tears down Ring."""
        app = Gtk.Application.get_default()
        if app is None:
            return
        for win in app.get_windows():
            stop_runtime_streams = getattr(win, "stop_runtime_streams", None)
            if callable(stop_runtime_streams):
                stop_runtime_streams()

    def _show_sign_in_dialog(self) -> None:
        from halo_gtk.auth_dialog import AuthDialog

        root = self.get_root()
        dialog = AuthDialog()
        if isinstance(root, Gtk.Window):
            dialog.present(root)
        else:
            dialog.present()

    def _apply_app_settings(self) -> None:
        app = Gtk.Application.get_default()
        if hasattr(app, "apply_background_settings"):
            app.apply_background_settings()
