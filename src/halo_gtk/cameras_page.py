"""Cameras page — deterministic camera grid with size modes and drag-to-reorder."""

from __future__ import annotations

import io
import logging
import threading

import gi

from halo_gtk import camera_privacy

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from halo_gtk import camera_lighting, device_commands, device_names, live_layouts  # noqa: E402
from halo_gtk import config as _cfg  # noqa: E402
from halo_gtk.camera_settings import CameraSettingsWindow  # noqa: E402
from halo_gtk.camera_tile import (  # noqa: E402
    _SIZE_MODES,
    CameraTile,
    _density_columns,
    _safe_device_text,
    _session_for_camera,
)
from halo_gtk.live_sessions import (  # noqa: E402
    LIVE_MONITORING_OWNER,
    StreamLimitExceeded,
    get_live_session_manager,
)
from halo_gtk.log_redaction import redact_text  # noqa: E402
from halo_gtk.network_status import camera_network_status  # noqa: E402
from halo_gtk.power_status import camera_on_battery, camera_power_status  # noqa: E402
from halo_gtk.preview import CachedSnapshot  # noqa: E402
from halo_gtk.ring_client import get_client  # noqa: E402
from halo_gtk.ring_events import normalized_event_kind  # noqa: E402
from halo_gtk.ui_feedback import save_preferences, show_toast  # noqa: E402
from halo_gtk.view_reads import LatestRead, ReadState  # noqa: E402

_log = logging.getLogger(__name__)

# Families that support snapshot capture.
_SNAPSHOT_FAMILIES = frozenset({"doorbots", "authorized_doorbots", "stickup_cams"})

_PREVIEW_BLUR_REFERENCE_SHORT_EDGE = 360
_PREVIEW_BLUR_REFERENCE_RADIUS = 9
_PREVIEW_BLUR_PASSES = 3
_PREVIEW_BLUR_BRIGHTNESS = 0.75

_DEFAULT_LIVE_MONITORING_MAX_STREAMS = 4
_EXPERIMENTAL_LIVE_MONITORING_MAX_STREAMS = 6


def _reorder_ids(order: list[int], available_ids: set[int], src_id: int, dst_id: int) -> list[int]:
    """Return *order* with src moved to dst, limited to currently available devices."""
    ordered = [did for did in order if did in available_ids]
    if src_id not in ordered or dst_id not in ordered:
        return ordered

    src_idx = ordered.index(src_id)
    dst_idx = ordered.index(dst_id)
    ordered.pop(src_idx)
    ordered.insert(dst_idx, src_id)
    return ordered


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------


def _preview_blur_radius(width: int, height: int) -> float:
    short_edge = max(1, min(width, height))
    return max(
        2.0,
        _PREVIEW_BLUR_REFERENCE_RADIUS * short_edge / _PREVIEW_BLUR_REFERENCE_SHORT_EDGE,
    )


def _apply_preview_blur(png_bytes: bytes) -> bytes | None:
    """Obscure a previously allowed preview for the motion-disabled state."""
    try:
        from PIL import Image, ImageEnhance, ImageFilter

        with Image.open(io.BytesIO(png_bytes)) as source:
            # Blur at thumbnail scale. Only the sharp preview needs full resolution.
            source.thumbnail((320, 180), Image.Resampling.BILINEAR, reducing_gap=2)
            img = source.convert("RGB")
        radius = _preview_blur_radius(*img.size)
        for _ in range(_PREVIEW_BLUR_PASSES):
            img = img.filter(ImageFilter.GaussianBlur(radius=radius))
        img = ImageEnhance.Brightness(img).enhance(_PREVIEW_BLUR_BRIGHTNESS)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception as exc:
        _log.debug("preview blur failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Cameras page
# ---------------------------------------------------------------------------


class _EmbeddedCameraStatus(Gtk.Box):
    """A naturally sized empty state inside the overview's outer scroller."""

    def __init__(self) -> None:
        super().__init__(spacing=12, css_classes=["card"])
        self.append(
            Gtk.Image(
                icon_name="camera-video-symbolic",
                pixel_size=24,
                margin_start=16,
                css_classes=["dim-label"],
            )
        )
        text = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            margin_top=16,
            margin_bottom=16,
            margin_end=16,
            hexpand=True,
        )
        self._title = Gtk.Label(xalign=0, wrap=True, css_classes=["heading"])
        self._description = Gtk.Label(xalign=0, wrap=True, css_classes=["dim-label"])
        text.append(self._title)
        text.append(self._description)
        self.append(text)
        self.set_title("No cameras")
        self.set_description("Sign in to see your Ring cameras.")

    def set_title(self, title: str) -> None:
        self._title.set_label(title)

    def set_description(self, description: str) -> None:
        self._description.set_label(description)
        self._description.set_visible(bool(description))


class CamerasPage(Gtk.Box):
    """Camera grid for the dashboard or multi-camera monitoring page."""

    def __init__(
        self,
        on_open_live_focus,
        *,
        on_open_history=None,
        show_monitoring_controls: bool = False,
        embedded: bool = False,
        grid_size_config_key: str = "camera_grid_size",
        camera_order_config_key: str = "camera_order",
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self._on_open_live_focus = on_open_live_focus
        self._on_open_history = on_open_history
        self._show_monitoring_controls = show_monitoring_controls
        self._embedded = embedded and not show_monitoring_controls
        if self._embedded:
            self.set_vexpand(False)
        self._grid_size_config_key = grid_size_config_key
        self._camera_order_config_key = camera_order_config_key

        # device_id → CameraTile
        self._cards: dict[int, CameraTile] = {}
        self._devices: list = []
        # device_id → GLib source_id for fallback refresh.
        self._refresh_timers: dict[int, int] = {}
        # Images, receipt times and permission leases must be retained and evicted together.
        self._snapshot_cache: dict[int, camera_privacy.CameraPreview] = {}
        # Keep only an obscured copy across a motion setting change. The regular
        # preview and its lease still expire and are never reused after revocation.
        self._obscured_previews: dict[int, camera_privacy.CameraPreview] = {}
        self._snapshot_generation = 0
        self._snapshot_cancel_event = threading.Event()
        self._snapshot_inflight_generations: dict[int, int] = {}
        self._snapshot_pending_events: dict[int, object | None] = {}
        self._snapshot_restart_timer_ids: set[int] = set()
        self._snapshot_updates_active = False
        self._event_client = None
        self._inventory_bound = False
        self._devices_request_generation = 0
        self._inventory_reads = LatestRead("halo-camera-inventory")
        self._layout_editing = False
        self._monitoring_active = False
        self._active_monitoring_stream_ids: set[int] = set()
        self._waiting_for_privacy = {}
        self._selected_device_id: int | None = None

        self._load_wall_preferences()
        self._layout_records: list[dict] = []
        self._current_saved_layout_id: str | None = None
        self._current_layout_label = live_layouts.DEFAULT_LAYOUT_NAME
        self._build_ui()
        self._privacy_watch = camera_privacy.PrivacyWatch(self._on_camera_receipt)

    def _load_wall_preferences(self):
        self._preference_generation = getattr(get_client(), "_published_generation", None)
        cfg = _cfg.load()
        default_size = (
            live_layouts.DEFAULT_LAYOUT_SIZE if self._show_monitoring_controls else "medium"
        )
        self._size_mode: str = (
            "medium"
            if getattr(self, "_embedded", False)
            else cfg.get(self._grid_size_config_key, default_size)
        )
        if self._size_mode not in _SIZE_MODES:
            self._size_mode = default_size
        self._order: list[int] = cfg.get(self._camera_order_config_key, [])
        if getattr(self, "_embedded", False):
            self._order = cfg.get("live_monitoring_camera_order") or self._order
        selected_ids = cfg.get("live_monitoring_camera_ids")
        self._live_camera_ids: set[int] | None = None if selected_ids is None else set(selected_ids)
        self._legacy_hidden_ids = set(cfg.get("live_monitoring_hidden_camera_ids", []))

    def _on_camera_receipt(self) -> None:
        """Reconcile the visible wall after an inventory change without restarting streams."""
        client = self._event_client
        if (
            client is not None
            and client is get_client()
            and (self._inventory_bound or self._inventory_retry.get_visible())
        ):
            if not self._inventory_bound:
                receipt = client.camera_privacy.latest_receipt
                if receipt is None or receipt == self._receipt_at_load:
                    return
            cameras = [
                device for device in client.all_devices if device.family in _SNAPSHOT_FAMILIES
            ]
            previous = {device.id: device for device in self._devices}
            if (
                not self._inventory_bound
                or len(cameras) != len(previous)
                or any(previous.get(device.id) is not device for device in cameras)
            ):
                self._populate_devices(cameras, reconcile=True)
                return
        self._refresh_camera_privacy()

    def _refresh_camera_privacy(self) -> None:
        for device_id, snapshot in tuple(self._snapshot_cache.items()):
            if not camera_privacy.lease_is_current(snapshot.lease):
                self._snapshot_cache.pop(device_id, None)
                tile = self._cards.get(device_id)
                if tile is not None:
                    tile.clear_snapshot()
        devices = {device.id: device for device in self._devices}
        for device_id, preview in tuple(self._obscured_previews.items()):
            device = devices.get(device_id)
            if (
                device is not preview.lease.device
                or not camera_privacy.lease_owner_is_current(preview.lease)
                or camera_privacy.current_view(device).live_allowed is False
            ):
                self._obscured_previews.pop(device_id, None)
        for device_id, tile in self._cards.items():
            preview = self._obscured_previews.get(device_id)
            tile.refresh_privacy(preview.data if preview is not None else None)

        if self._waiting_for_privacy:
            self._resume_after_privacy_refresh()

    def _resume_after_privacy_refresh(self) -> None:
        for key, (client, tile, deadline) in tuple(self._waiting_for_privacy.items()):
            if (
                client is self._event_client
                and client is get_client()
                and self._cards.get(key) is tile
                and key in self._current_live_camera_ids()
                and camera_privacy.privacy_time() < deadline
            ):
                view = client.camera_privacy.view(tile.device)
                if view.reason == "stale":
                    continue
                if view.live_allowed is True:
                    try:
                        # Acquire a new grant, never restore listening or talkback.
                        tile.start_live_monitoring(
                            0.0, max_streams=self._max_live_monitoring_streams()
                        )
                    except StreamLimitExceeded:
                        continue
            self._waiting_for_privacy.pop(key, None)
        self._sync_monitoring_activity()
        self._update_monitoring_buttons()

    def do_unroot(self) -> None:
        self._privacy_watch.close()
        self.stop_live_monitoring()
        self.deactivate_snapshot_updates()
        self._clear_grid()
        Gtk.Box.do_unroot(self)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        grid_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            hexpand=True,
            vexpand=not self._embedded,
        )
        if self._show_monitoring_controls:
            grid_box.set_margin_top(24)
            grid_box.set_margin_bottom(24)
            grid_box.set_margin_start(24)
            grid_box.set_margin_end(24)

        if self._show_monitoring_controls:
            title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            title_copy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, hexpand=True)
            title = Gtk.Label(label="Cameras", xalign=0)
            title.add_css_class("halo-page-heading")
            title_copy.append(title)
            self._layout_status_label = Gtk.Label(
                label="All cameras",
                xalign=0,
                hexpand=True,
                ellipsize=Pango.EllipsizeMode.END,
            )
            self._layout_status_label.add_css_class("halo-page-subtitle")
            title_copy.append(self._layout_status_label)
            title_row.append(title_copy)
            self._inspector_toggle = Gtk.ToggleButton(
                icon_name="sidebar-show-right-symbolic",
                tooltip_text="Show selected camera",
                active=False,
            )
            self._inspector_toggle.add_css_class("flat")
            self._inspector_toggle.connect("toggled", self._on_inspector_toggled)
            title_row.append(self._inspector_toggle)
            grid_box.append(title_row)
            grid_box.append(self._build_monitoring_toolbar())
        else:
            toolbar = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                spacing=8,
                halign=Gtk.Align.END,
            )
            toolbar.append(Gtk.Label(label="Density", css_classes=["dim-label"]))
            toolbar.append(self._build_density_controls())
            self._layout_btn = self._build_reorder_button()
            toolbar.append(self._layout_btn)
            if not self._embedded:
                grid_box.append(toolbar)

        self._status_page = (
            _EmbeddedCameraStatus()
            if self._embedded
            else Adw.StatusPage(
                icon_name="camera-video-symbolic",
                title="No cameras",
                description="Sign in to see your Ring cameras.",
                vexpand=True,
            )
        )
        self._status_page.set_visible(True)
        grid_box.append(self._status_page)
        self._inventory_retry = Gtk.Button(label="Retry", visible=False, halign=Gtk.Align.CENTER)
        self._inventory_retry.connect("clicked", lambda *_: self.refresh())
        grid_box.append(self._inventory_retry)

        if self._embedded:
            self._scroll = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        else:
            self._scroll = Gtk.ScrolledWindow(
                vexpand=True,
                visible=False,
                hscrollbar_policy=Gtk.PolicyType.NEVER,
                vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            )
        grid_box.append(self._scroll)

        self._grid = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            homogeneous=True,
            min_children_per_line=1,
            max_children_per_line=3 if self._embedded else _density_columns(self._size_mode),
            column_spacing=16,
            row_spacing=16,
            margin_top=2,
            margin_bottom=2,
            margin_start=2,
            margin_end=2,
            hexpand=True,
            vexpand=False,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.START,
        )
        self._grid.add_css_class("camera-grid")
        self._rebuild_grid()
        if self._embedded:
            self._scroll.append(self._grid)
        else:
            self._scroll.set_child(self._grid)

        if not self._show_monitoring_controls:
            self.append(grid_box)
            return

        self._monitor_split = Adw.OverlaySplitView(
            hexpand=True,
            vexpand=True,
            sidebar_position=Gtk.PackType.END,
            min_sidebar_width=320,
            max_sidebar_width=380,
            sidebar_width_fraction=0.31,
            collapsed=False,
            show_sidebar=False,
        )
        self._monitor_split.set_content(grid_box)
        self._monitor_split.set_sidebar(self._build_monitoring_inspector())
        self._monitor_split.connect("notify::show-sidebar", self._sync_inspector_toggle)
        self.append(self._monitor_split)

    @property
    def inspector_split_view(self) -> Adw.OverlaySplitView | None:
        return getattr(self, "_monitor_split", None)

    def _build_density_controls(self) -> Gtk.Widget:
        size_box = Gtk.Box(css_classes=["linked"], spacing=0)
        self._size_btns: dict[str, Gtk.ToggleButton] = {}
        first_btn = None
        for mode, label in (("small", "S"), ("medium", "M"), ("large", "L")):
            columns = _density_columns(mode)
            noun = "camera" if columns == 1 else "cameras"
            btn = Gtk.ToggleButton(
                label=label,
                tooltip_text=f"{mode.title()} - up to {columns} {noun} per row",
            )
            btn.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [f"{mode.title()} density, up to {columns} {noun} per row"],
            )
            if first_btn is None:
                first_btn = btn
            else:
                btn.set_group(first_btn)
            btn.set_active(mode == self._size_mode)
            btn.connect("toggled", self._on_size_toggled, mode)
            size_box.append(btn)
            self._size_btns[mode] = btn
        return size_box

    def _refresh_density_control_labels(self) -> None:
        for mode, button in self._size_btns.items():
            columns = _density_columns(mode)
            noun = "camera" if columns == 1 else "cameras"
            button.set_tooltip_text(f"{mode.title()} - up to {columns} {noun} per row")
            button.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [f"{mode.title()} density, up to {columns} {noun} per row"],
            )

    def _build_reorder_button(self) -> Gtk.ToggleButton:
        button = Gtk.ToggleButton(
            icon_name="view-list-symbolic",
            tooltip_text="Edit camera layout",
        )
        button.add_css_class("flat")
        button.connect("toggled", self._on_layout_toggled)
        return button

    def _build_monitoring_toolbar(self) -> Gtk.Widget:
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        controls.add_css_class("halo-camera-toolbar")

        layout_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        layout_row.append(Gtk.Label(label="Layout", xalign=0))
        self._layout_menu_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=2,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        self._layout_popover = Gtk.Popover(child=self._layout_menu_box)
        self._layout_name = Gtk.Label(
            label=live_layouts.DEFAULT_LAYOUT_NAME,
            ellipsize=Pango.EllipsizeMode.END,
            xalign=0,
        )
        self._layout_select_btn = Gtk.MenuButton(
            child=self._layout_name,
            always_show_arrow=True,
            tooltip_text="Choose saved layout",
            popover=self._layout_popover,
            hexpand=True,
        )
        layout_row.append(self._layout_select_btn)
        self._save_layout_btn = Gtk.Button(
            icon_name="document-save-symbolic", tooltip_text="Save current layout"
        )
        self._save_layout_btn.connect("clicked", self._on_save_live_layout)
        layout_row.append(self._save_layout_btn)
        self._rename_layout_btn = Gtk.Button(
            icon_name="document-edit-symbolic",
            tooltip_text="Rename saved layout",
            visible=False,
        )
        self._rename_layout_btn.connect("clicked", self._on_rename_live_layout)
        layout_row.append(self._rename_layout_btn)
        self._delete_layout_btn = Gtk.Button(
            icon_name="edit-delete-symbolic",
            tooltip_text="Delete saved layout",
            visible=False,
        )
        self._delete_layout_btn.connect("clicked", self._on_delete_live_layout)
        layout_row.append(self._delete_layout_btn)
        controls.append(layout_row)

        action_rows = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=3,
            column_spacing=12,
            row_spacing=8,
            homogeneous=False,
        )
        stream_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        selection_contents = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )
        self._live_camera_count = Gtk.Label(
            halign=Gtk.Align.START, css_classes=["caption", "dim-label"]
        )
        selection_contents.append(self._live_camera_count)
        self._live_camera_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        selection_contents.append(
            Gtk.ScrolledWindow(
                child=self._live_camera_list,
                hscrollbar_policy=Gtk.PolicyType.NEVER,
                propagate_natural_width=True,
                propagate_natural_height=True,
                max_content_height=300,
            )
        )
        self._live_camera_checks: dict[int, Gtk.CheckButton] = {}
        self._live_camera_btn = Gtk.MenuButton(
            label="Live Cameras",
            tooltip_text="Choose which cameras to stream together",
            popover=Gtk.Popover(child=selection_contents),
            sensitive=False,
        )
        action_rows.append(self._live_camera_btn)
        self._play_btn = Gtk.Button(
            label="Start Live",
            tooltip_text="Start selected live streams",
            sensitive=False,
            css_classes=["suggested-action"],
        )
        self._play_btn.connect("clicked", self._on_monitoring_play)
        stream_row.append(self._play_btn)
        self._stop_btn = Gtk.Button(
            label="Stop All",
            tooltip_text="Stop all live cameras",
            sensitive=False,
        )
        self._stop_btn.connect("clicked", self._on_monitoring_stop)
        stream_row.append(self._stop_btn)
        action_rows.append(stream_row)

        display_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        display_row.set_halign(Gtk.Align.END)
        display_row.append(self._build_density_controls())
        self._layout_btn = self._build_reorder_button()
        display_row.append(self._layout_btn)
        action_rows.append(display_row)
        controls.append(action_rows)
        return controls

    def _build_monitoring_inspector(self) -> Gtk.Widget:
        inspector = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            hexpand=False,
            vexpand=True,
        )
        inspector.add_css_class("monitor-inspector")
        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vexpand=True,
        )
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.add_css_class("inspector-content")
        scroller.set_child(content)
        inspector.append(scroller)

        self._selected_name = Gtk.Label(
            label="Select a camera", xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR
        )
        self._selected_name.add_css_class("title-2")
        content.append(self._selected_name)
        self._selected_model = Gtk.Label(
            label="Camera controls and health", xalign=0, ellipsize=Pango.EllipsizeMode.END
        )
        self._selected_model.add_css_class("dim-label")
        content.append(self._selected_model)

        self._inspector_open_btn = Gtk.Button(
            label="Open camera",
            icon_name="view-fullscreen-symbolic",
            sensitive=False,
        )
        self._inspector_open_btn.add_css_class("suggested-action")
        self._inspector_open_btn.connect("clicked", self._on_inspector_open)
        content.append(self._inspector_open_btn)

        content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        health_title = Gtk.Label(label="Camera health", xalign=0)
        health_title.add_css_class("heading")
        content.append(health_title)
        health = Gtk.Grid(column_spacing=16, row_spacing=9)
        self._selected_status = self._add_inspector_detail(health, 0, "Status")
        self._selected_network = self._add_inspector_detail(health, 1, "Network")
        self._selected_power = self._add_inspector_detail(health, 2, "Power")
        self._selected_motion = self._add_inspector_detail(health, 3, "Motion")
        content.append(health)

        content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        controls_title = Gtk.Label(label="Audio and controls", xalign=0)
        controls_title.add_css_class("heading")
        content.append(controls_title)

        audio_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        audio_copy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, hexpand=True)
        incoming = Gtk.Label(label="Incoming audio", xalign=0)
        incoming.add_css_class("heading")
        audio_copy.append(incoming)
        audio_note = Gtk.Label(label="Hear sound from this camera", xalign=0, wrap=True)
        audio_note.add_css_class("dim-label")
        audio_copy.append(audio_note)
        audio_row.append(audio_copy)
        self._audio_controls_slot = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            valign=Gtk.Align.CENTER,
        )
        audio_row.append(self._audio_controls_slot)
        content.append(audio_row)

        command_grid = Gtk.Grid(column_homogeneous=True, column_spacing=8, row_spacing=8)
        self._talk_control_slot = Gtk.Box(hexpand=True)
        self._light_control_slot = Gtk.Box(hexpand=True)
        self._siren_control_slot = Gtk.Box(hexpand=True)
        command_grid.attach(self._talk_control_slot, 0, 0, 1, 1)
        command_grid.attach(self._light_control_slot, 1, 0, 1, 1)
        command_grid.attach(self._siren_control_slot, 0, 1, 2, 1)
        content.append(command_grid)

        content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        navigation = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        navigation.add_css_class("linked")
        self._inspector_history_btn = Gtk.Button(
            label="History",
            icon_name="document-open-recent-symbolic",
            hexpand=True,
            sensitive=False,
        )
        self._inspector_history_btn.connect("clicked", self._on_inspector_history)
        navigation.append(self._inspector_history_btn)
        self._inspector_settings_btn = Gtk.Button(
            label="Settings",
            icon_name="preferences-system-symbolic",
            hexpand=True,
            sensitive=False,
        )
        self._inspector_settings_btn.connect("clicked", self._on_inspector_settings)
        navigation.append(self._inspector_settings_btn)
        content.append(navigation)
        return inspector

    @staticmethod
    def _add_inspector_detail(grid: Gtk.Grid, row: int, key: str) -> Gtk.Label:
        key_label = Gtk.Label(label=key, xalign=0)
        key_label.add_css_class("dim-label")
        grid.attach(key_label, 0, row, 1, 1)
        value = Gtk.Label(label="Not available", xalign=0, wrap=True, hexpand=True)
        grid.attach(value, 1, row, 1, 1)
        return value

    @staticmethod
    def _remove_all_children(container: Gtk.Box) -> None:
        while (child := container.get_first_child()) is not None:
            container.remove(child)

    @staticmethod
    def _append_reparented(container: Gtk.Box, widget: Gtk.Widget | None) -> None:
        if widget is None:
            return
        parent = widget.get_parent()
        if parent is container:
            return
        if parent is not None and hasattr(parent, "remove"):
            parent.remove(widget)
        container.append(widget)

    def _clear_inspector_controls(self) -> None:
        if not self._show_monitoring_controls or not hasattr(self, "_audio_controls_slot"):
            return
        for container in (
            self._audio_controls_slot,
            self._talk_control_slot,
            self._light_control_slot,
            self._siren_control_slot,
        ):
            self._remove_all_children(container)

    def select_after_refresh(self, device):
        """Carry a Devices selection across one asynchronous wall refresh."""
        self._requested_controls = (self._devices_request_generation, device)

    def _select_monitoring_camera(self, device, *, reveal: bool = True) -> None:
        if not self._show_monitoring_controls:
            return
        device_id = int(device.id)
        tile = self._cards.get(device_id)
        if tile is None:
            return
        previous_tile = self._cards.get(self._selected_device_id)
        if previous_tile is not None and previous_tile is not tile:
            previous_tile.stop_talking()
        self._selected_device_id = device_id
        for candidate_id, candidate in self._cards.items():
            candidate.set_selected(candidate_id == device_id)

        self._selected_name.set_label(device_names.display_name(device))
        self._selected_model.set_label(_safe_device_text(device, "model", "Ring camera"))
        self._inspector_open_btn.set_sensitive(True)
        self._inspector_settings_btn.set_sensitive(True)
        self._inspector_history_btn.set_sensitive(self._on_open_history is not None)

        self._refresh_monitoring_inspector()
        self._clear_inspector_controls()
        self._append_reparented(self._audio_controls_slot, tile._volume_btn)
        self._append_reparented(self._audio_controls_slot, tile._volume_scale)
        self._append_reparented(self._talk_control_slot, tile._mic_btn)
        self._append_reparented(self._light_control_slot, tile._light_btn)
        self._append_reparented(self._siren_control_slot, tile._siren_btn)
        self._talk_control_slot.set_visible(tile._mic_btn.get_visible())
        self._light_control_slot.set_visible(tile._light_btn is not None)
        self._siren_control_slot.set_visible(tile._siren_btn is not None)
        if reveal:
            self._monitor_split.set_show_sidebar(True)

    def _refresh_monitoring_inspector(self) -> None:
        if not self._show_monitoring_controls or self._selected_device_id is None:
            return
        tile = self._cards.get(self._selected_device_id)
        if tile is None:
            return
        session = _session_for_camera(tile.device)
        if session is not None and session.active:
            state = getattr(session.state, "value", str(session.state))
            status = "Live" if state == "active" else "Connecting"
        else:
            status = tile._stream_state_label.get_label()
        self._selected_status.set_label(status)
        self._selected_network.set_label(camera_network_status(tile.device).tooltip)
        self._selected_power.set_label(camera_power_status(tile.device).tooltip)
        self._selected_motion.set_label(
            "Motion alerts on"
            if getattr(tile.device, "motion_detection", True)
            else "Motion detection off"
        )

    def _show_empty_monitoring_inspector(self) -> None:
        if not self._show_monitoring_controls or not hasattr(self, "_selected_name"):
            return
        self._clear_inspector_controls()
        self._selected_name.set_label("Select a camera")
        self._selected_model.set_label("Camera controls and health")
        for label in (
            self._selected_status,
            self._selected_network,
            self._selected_power,
            self._selected_motion,
        ):
            label.set_label("Not available")
        self._inspector_open_btn.set_sensitive(False)
        self._inspector_history_btn.set_sensitive(False)
        self._inspector_settings_btn.set_sensitive(False)

    def _on_inspector_toggled(self, button: Gtk.ToggleButton) -> None:
        if hasattr(self, "_monitor_split") and (
            self._monitor_split.get_show_sidebar() != button.get_active()
        ):
            self._monitor_split.set_show_sidebar(button.get_active())

    def _sync_inspector_toggle(self, split_view: Adw.OverlaySplitView, _param) -> None:
        if not split_view.get_show_sidebar():
            tile = self._selected_tile()
            if tile is not None:
                tile.stop_talking()
        if self._inspector_toggle.get_active() != split_view.get_show_sidebar():
            self._inspector_toggle.set_active(split_view.get_show_sidebar())

    def _selected_tile(self) -> CameraTile | None:
        if self._selected_device_id is None:
            return None
        return self._cards.get(self._selected_device_id)

    def _on_inspector_open(self, *_args) -> None:
        if (tile := self._selected_tile()) is not None:
            self._show_live(tile.device)

    def _on_inspector_history(self, *_args) -> None:
        if (tile := self._selected_tile()) is not None and self._on_open_history is not None:
            self._on_open_history(int(tile.device.id))

    def _on_inspector_settings(self, *_args) -> None:
        if (tile := self._selected_tile()) is not None:
            self._show_camera_settings(tile.device)

    # ------------------------------------------------------------------
    # Live monitoring controls
    # ------------------------------------------------------------------

    def _on_monitoring_play(self, *_args) -> None:
        if not self._can_start_live_monitoring():
            self._update_monitoring_buttons()
            return
        self._start_selected_monitoring_streams()
        self._update_monitoring_buttons()
        self._refresh_monitoring_inspector()

    def _on_monitoring_stop(self, *_args) -> None:
        self._monitoring_active = False
        get_live_session_manager().stop_all()
        self._stop_monitoring_streams()
        self._update_monitoring_buttons()
        self._refresh_monitoring_inspector()

    def _update_monitoring_buttons(self) -> None:
        if not self._show_monitoring_controls:
            return
        count = len(self._current_live_camera_ids())
        limit = self._max_live_monitoring_streams()
        self._live_camera_btn.set_label(f"Live Cameras · {count}/{limit}")
        if count == 0:
            tooltip = "Choose cameras to stream in Live Cameras"
        elif count > limit:
            tooltip = f"Choose up to {limit} cameras to stream together"
        else:
            tooltip = "Start selected live streams"
        busy = self._monitoring_active or bool(self._waiting_for_privacy)
        self._play_btn.set_sensitive(not busy and self._can_start_live_monitoring())
        self._play_btn.set_tooltip_text(tooltip)
        self._live_camera_btn.set_sensitive(bool(self._cards) and not busy)
        self._stop_btn.set_sensitive(busy)

    def _live_monitoring_start_volume(self) -> float:
        return 1.0 if _cfg.load().get("live_monitoring_unmute_on_start", False) else 0.0

    def _start_selected_monitoring_streams(self) -> None:
        if not self._show_monitoring_controls:
            return
        if not self._can_start_live_monitoring():
            self.stop_live_monitoring()
            return
        start_volume = self._live_monitoring_start_volume()
        for device_id in self._current_live_camera_ids():
            tile = self._cards[device_id]
            if not self._reserve_live_monitoring_stream(device_id):
                _log.error(
                    "Live Monitoring stream gate denied %s after reaching max; "
                    "stopping all streams",
                    device_names.ring_name(tile.device),
                )
                self.stop_live_monitoring()
                return
            try:
                started = tile.start_live_monitoring(
                    start_volume,
                    max_streams=self._max_live_monitoring_streams(),
                )
                if not started:
                    self._active_monitoring_stream_ids.discard(int(tile.device.id))
            except StreamLimitExceeded:
                _log.error(
                    "Live Monitoring stream manager denied %s after reaching max; "
                    "stopping all streams",
                    device_names.ring_name(tile.device),
                )
                self.stop_live_monitoring()
                return
        self._sync_monitoring_activity()

    def _sync_monitoring_activity(self) -> None:
        # The media watchdog can notice expiry before the next GTK tick.
        client = self._event_client
        if client is not None and client is get_client():
            for key in self._active_monitoring_stream_ids:
                tile = self._cards.get(key)
                if tile is not None and client.camera_privacy.view(tile.device).reason == "stale":
                    self._waiting_for_privacy.setdefault(
                        key, (client, tile, camera_privacy.privacy_time() + 30)
                    )
        manager = get_live_session_manager()
        self._active_monitoring_stream_ids = {
            device_id
            for device_id in self._cards
            if (
                (session := manager.session_for(device_id)) is not None
                and session.active
                and LIVE_MONITORING_OWNER in session.owners
            )
        }
        self._monitoring_active = bool(self._active_monitoring_stream_ids)

    def _stop_monitoring_streams(self) -> None:
        if not self._show_monitoring_controls:
            return
        for tile in self._cards.values():
            tile.stop_live_monitoring()
        self._active_monitoring_stream_ids.clear()
        self._waiting_for_privacy.clear()

    def _max_live_monitoring_streams(self) -> int:
        if _cfg.load().get("live_monitoring_allow_six_streams", False):
            return _EXPERIMENTAL_LIVE_MONITORING_MAX_STREAMS
        return _DEFAULT_LIVE_MONITORING_MAX_STREAMS

    def _can_start_live_monitoring(self) -> bool:
        if not self._show_monitoring_controls:
            return True
        selected = self._current_live_camera_ids()
        return 0 < len(selected) <= self._max_live_monitoring_streams() and all(
            device_id in self._cards for device_id in selected
        )

    def _reserve_live_monitoring_stream(self, device_id: int) -> bool:
        max_streams = self._max_live_monitoring_streams()
        manager = get_live_session_manager()
        active_ids = {
            existing_id
            for existing_id in self._cards
            if (
                (session := manager.session_for(existing_id)) is not None
                and session.active
                and LIVE_MONITORING_OWNER in session.owners
            )
        }
        self._active_monitoring_stream_ids = active_ids

        # Reusing a focused session does not consume another stream slot.
        existing = manager.session_for(device_id)
        if existing is not None and existing.active:
            active_ids.add(device_id)
            return True
        if manager.reservation_count() >= max_streams:
            return False
        active_ids.add(device_id)
        return True

    # ------------------------------------------------------------------
    # Saved Live Monitoring layouts
    # ------------------------------------------------------------------

    def _available_device_ids(self) -> set[int]:
        return {device.id for device in self._devices}

    def _alphabetical_device_ids(self) -> list[int]:
        return [
            device.id
            for device in sorted(self._devices, key=lambda d: device_names.display_name(d))
        ]

    def _complete_order(self, order: list[int] | None = None, *, keep_missing=False) -> list[int]:
        available = self._available_device_ids()
        base_order = self._order if order is None else order
        ordered: list[int] = []
        seen: set[int] = set()
        for device_id in base_order:
            if (not keep_missing and device_id not in available) or device_id in seen:
                continue
            ordered.append(device_id)
            seen.add(device_id)

        missing = [
            device
            for device in sorted(self._devices, key=lambda d: device_names.display_name(d))
            if device.id not in seen
        ]
        ordered.extend(device.id for device in missing)
        return ordered

    def _current_live_camera_ids(self) -> list[int]:
        if self._live_camera_ids is not None:
            return [
                device_id
                for device_id in self._complete_order()
                if device_id in self._live_camera_ids
            ]
        if self._legacy_hidden_ids:
            return [
                device_id
                for device_id in self._complete_order()
                if device_id not in self._legacy_hidden_ids
            ]
        defaults = set(self._default_live_camera_ids())
        return [device_id for device_id in self._complete_order() if device_id in defaults]

    def _default_live_camera_ids(self) -> list[int]:
        return self._alphabetical_device_ids()[: self._max_live_monitoring_streams()]

    def _is_default_live_layout(self) -> bool:
        if not self._show_monitoring_controls:
            return False
        if self._size_mode != live_layouts.DEFAULT_LAYOUT_SIZE:
            return False
        if not self._devices:
            return True
        return (
            self._complete_order() == self._alphabetical_device_ids()
            and self._current_live_camera_ids() == self._default_live_camera_ids()
        )

    def _layout_is_default_equivalent(self, layout: dict) -> bool:
        if layout.get("size") != live_layouts.DEFAULT_LAYOUT_SIZE:
            return False
        available = self._available_device_ids()
        saved_visible = [
            device_id for device_id in layout.get("visible", []) if device_id in available
        ]
        if saved_visible != self._default_live_camera_ids():
            return False
        return self._complete_order(layout.get("order", [])) == self._alphabetical_device_ids()

    def _live_layout_matches(self, layout: dict) -> bool:
        if self._size_mode != layout.get("size"):
            return False
        if self._complete_order(layout.get("order", [])) != self._complete_order():
            return False
        available = self._available_device_ids()
        saved_visible = {
            device_id for device_id in layout.get("visible", []) if device_id in available
        }
        return saved_visible == set(self._current_live_camera_ids())

    def _refresh_live_layout_state(self) -> None:
        if not self._show_monitoring_controls:
            return

        loaded_layouts = live_layouts.load_layouts()
        self._layout_records = [
            layout for layout in loaded_layouts if not self._layout_is_default_equivalent(layout)
        ]
        # Equivalence uses only the currently available cameras. A missing device
        # must not turn an ordinary refresh into deletion of a saved layout.
        self._current_saved_layout_id = None
        if self._is_default_live_layout():
            label = live_layouts.DEFAULT_LAYOUT_NAME
        else:
            matched = next(
                (layout for layout in self._layout_records if self._live_layout_matches(layout)),
                None,
            )
            if matched is None:
                label = live_layouts.next_custom_name(self._layout_records)
            else:
                self._current_saved_layout_id = matched["id"]
                label = matched["name"]

        self._current_layout_label = label
        self._layout_name.set_label(label)
        unreadable = live_layouts.read_failed()
        if hasattr(self, "_layout_status_label"):
            count = len(self._devices)
            noun = "camera" if count == 1 else "cameras"
            self._layout_status_label.set_label(
                "Saved layouts unreadable · restore the layout file"
                if unreadable
                else f"{count} {noun}"
            )
        is_default = label == live_layouts.DEFAULT_LAYOUT_NAME
        has_saved_match = self._current_saved_layout_id is not None
        self._save_layout_btn.set_sensitive(not is_default and not unreadable)
        self._rename_layout_btn.set_visible(has_saved_match and not unreadable)
        self._delete_layout_btn.set_visible(has_saved_match and not unreadable)
        self._rebuild_live_layout_menu()

    def _rebuild_live_layout_menu(self) -> None:
        if not self._show_monitoring_controls:
            return

        while (child := self._layout_menu_box.get_first_child()) is not None:
            self._layout_menu_box.remove(child)

        default_btn = Gtk.Button(label=live_layouts.DEFAULT_LAYOUT_NAME, css_classes=["flat"])
        default_btn.connect("clicked", self._on_select_default_live_layout)
        self._layout_menu_box.append(default_btn)

        for layout in self._layout_records:
            btn = Gtk.Button(
                child=Gtk.Label(
                    label=layout["name"],
                    max_width_chars=18,
                    ellipsize=Pango.EllipsizeMode.END,
                    xalign=0,
                ),
                tooltip_text=layout["name"],
                css_classes=["flat"],
            )
            btn.connect("clicked", self._on_select_saved_live_layout, layout["id"])
            self._layout_menu_box.append(btn)

    def _on_select_default_live_layout(self, *_args) -> None:
        self._layout_popover.popdown()
        self._size_mode = live_layouts.DEFAULT_LAYOUT_SIZE
        self._order = self._alphabetical_device_ids()
        self._live_camera_ids = None
        self._legacy_hidden_ids.clear()
        self._set_size_button_state()
        if self._persist_live_monitoring_state(default_order=True):
            self._populate_devices(self._devices)

    def _on_select_saved_live_layout(self, _button: Gtk.Button, layout_id: str) -> None:
        self._layout_popover.popdown()
        layout = next(
            (item for item in live_layouts.load_layouts() if item.get("id") == layout_id),
            None,
        )
        if layout is None:
            self._refresh_live_layout_state()
            return

        self._size_mode = layout.get("size", live_layouts.DEFAULT_LAYOUT_SIZE)
        if self._size_mode not in _SIZE_MODES:
            self._size_mode = live_layouts.DEFAULT_LAYOUT_SIZE

        self._order = self._complete_order(layout.get("order", []), keep_missing=True)
        # Saved layouts used "visible" for their live stream membership.
        self._live_camera_ids = set(layout.get("visible", []))
        self._set_size_button_state()
        if self._persist_live_monitoring_state():
            self._populate_devices(self._devices)

    def _set_size_button_state(self) -> None:
        if not hasattr(self, "_size_btns"):
            return
        button = self._size_btns.get(self._size_mode)
        if button is not None and not button.get_active():
            button.set_active(True)

    def _save_wall(self, write, *, restore=None) -> bool:
        if getattr(self, "_preference_generation", None) != getattr(
            get_client(), "_published_generation", None
        ):
            show_toast(self, "The Ring account changed. Reopen Cameras before editing layouts.")
            return False
        return save_preferences(
            write,
            lambda message: show_toast(self, message),
            restore=restore,
            subject="camera layout",
        )

    def _restore_wall(self):
        self._load_wall_preferences()
        self._order = self._complete_order(keep_missing=True)
        self._set_size_button_state()
        self._rebuild_grid()
        self._rebuild_live_camera_selection(self._devices)
        self._refresh_live_layout_state()

    def _persist_live_monitoring_state(self, *, default_order: bool = False) -> bool:
        cfg = _cfg.load()
        cfg[self._grid_size_config_key] = self._size_mode
        cfg[self._camera_order_config_key] = (
            [] if default_order else self._complete_order(keep_missing=True)
        )
        cfg["live_monitoring_camera_ids"] = (
            None if self._live_camera_ids is None else sorted(self._live_camera_ids)
        )
        cfg["live_monitoring_hidden_camera_ids"] = sorted(self._legacy_hidden_ids)
        return self._save_wall(lambda: _cfg.save(cfg), restore=self._restore_wall)

    def _current_live_layout_payload(self) -> tuple[str, list[int], list[int]]:
        selected = self._current_live_camera_ids()
        if self._live_camera_ids is not None:
            selected.extend(sorted(self._live_camera_ids.difference(selected)))
        return self._size_mode, self._complete_order(keep_missing=True), selected

    def _on_save_live_layout(self, *_args) -> None:
        if self._is_default_live_layout():
            return
        fallback_name = (
            live_layouts.next_custom_name(self._layout_records)
            if self._current_layout_label == live_layouts.DEFAULT_LAYOUT_NAME
            else self._current_layout_label
        )
        self._present_layout_name_dialog(
            heading="Save Layout",
            default_name=fallback_name,
            initial_text="",
            on_save=lambda text: self._save_live_layout(text, fallback_name),
        )

    def _save_live_layout(self, text: str, fallback_name: str) -> None:
        if self._save_wall(lambda: self._write_live_layout(text, fallback_name)):
            self._refresh_live_layout_state()

    def _write_live_layout(self, text, fallback_name):
        size, order, visible = self._current_live_layout_payload()
        if self._current_saved_layout_id is not None:
            updated = live_layouts.update_layout(
                self._current_saved_layout_id,
                name=text or fallback_name,
                size=size,
                order=order,
                visible=visible,
            )
            if updated is not None:
                self._current_saved_layout_id = updated["id"]
        else:
            saved = live_layouts.save_new_layout(
                name=text,
                fallback_name=fallback_name,
                size=size,
                order=order,
                visible=visible,
            )
            self._current_saved_layout_id = saved["id"]

    def _on_rename_live_layout(self, *_args) -> None:
        if self._current_saved_layout_id is None:
            return
        current_name = self._current_layout_label
        self._present_layout_name_dialog(
            heading="Rename Layout",
            default_name=current_name,
            initial_text=current_name,
            on_save=lambda text: self._rename_live_layout(text, current_name),
        )

    def _rename_live_layout(self, text: str, current_name: str) -> None:
        if self._current_saved_layout_id is None:
            return
        if not text.strip() or text.strip() == current_name:
            return
        if self._save_wall(
            lambda: live_layouts.update_layout(self._current_saved_layout_id, name=text)
        ):
            self._refresh_live_layout_state()

    def _on_delete_live_layout(self, *_args) -> None:
        if self._current_saved_layout_id is None:
            return

        dialog = Adw.AlertDialog(
            heading="Delete Layout?",
            body=f'Delete saved layout "{self._current_layout_label}"?',
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect(
            "response",
            self._on_delete_live_layout_confirmed,
            get_client(),
            self._current_saved_layout_id,
        )
        root = self.get_root()
        dialog.present(root if isinstance(root, Gtk.Window) else self)

    def _on_delete_live_layout_confirmed(self, _dialog, response: str, owner, layout_id) -> None:
        if (
            response != "delete"
            or get_client() is not owner
            or self._current_saved_layout_id != layout_id
        ):
            return
        if not self._save_wall(lambda: live_layouts.delete_layout(self._current_saved_layout_id)):
            return
        self._current_saved_layout_id = None
        self._refresh_live_layout_state()

    def _present_layout_name_dialog(
        self,
        *,
        heading: str,
        default_name: str,
        initial_text: str,
        on_save,
    ) -> None:
        dialog = Adw.AlertDialog(
            heading=heading,
            body="Give this custom layout a nickname?",
        )
        entry = Gtk.Entry(
            placeholder_text=default_name,
            max_length=live_layouts.MAX_LAYOUT_NAME_LENGTH,
        )
        if initial_text:
            entry.set_text(initial_text)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_default_response("save")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        owner, layout_id = get_client(), self._current_saved_layout_id

        def _on_response(_dialog, response: str) -> None:
            if (
                response == "save"
                and get_client() is owner
                and layout_id == self._current_saved_layout_id
            ):
                on_save(entry.get_text())

        dialog.connect("response", _on_response)
        root = self.get_root()
        dialog.present(root if isinstance(root, Gtk.Window) else self)

    def _rebuild_live_camera_selection(self, devices: list) -> None:
        if not self._show_monitoring_controls:
            return

        self._remove_all_children(self._live_camera_list)
        self._live_camera_checks.clear()
        selection = set(self._current_live_camera_ids())
        for device in devices:
            label = device_names.display_name(device)
            check = Gtk.CheckButton(
                child=Gtk.Label(
                    label=label, max_width_chars=18, ellipsize=Pango.EllipsizeMode.END, xalign=0
                ),
                tooltip_text=label,
            )
            check.set_active(device.id in selection)
            check.connect("toggled", self._on_live_camera_toggled, device.id)
            self._live_camera_list.append(check)
            self._live_camera_checks[device.id] = check
        self._update_live_camera_selection()

    def _update_live_camera_selection(self) -> None:
        selection = set(self._current_live_camera_ids())
        limit = self._max_live_monitoring_streams()
        self._live_camera_count.set_label(f"{len(selection)} selected · limit {limit}")
        has_space = len(selection) < limit
        for device_id, check in self._live_camera_checks.items():
            check.set_sensitive(device_id in selection or has_space)
        for device_id, tile in self._cards.items():
            tile.set_in_live_selection(device_id in selection)
        self._update_monitoring_buttons()

    def _on_live_camera_toggled(self, button: Gtk.CheckButton, device_id: int) -> None:
        selected = set(self._current_live_camera_ids())
        was_active = device_id in selected
        is_active = button.get_active()
        if is_active == was_active:
            return
        if self._monitoring_active or (
            is_active and len(selected) >= self._max_live_monitoring_streams()
        ):
            button.handler_block_by_func(self._on_live_camera_toggled)
            try:
                button.set_active(was_active)
            finally:
                button.handler_unblock_by_func(self._on_live_camera_toggled)
            return
        if self._live_camera_ids is None:
            self._live_camera_ids = selected
        if is_active:
            self._live_camera_ids.add(device_id)
        else:
            self._live_camera_ids.discard(device_id)

        if not self._persist_live_monitoring_state():
            return
        self._update_live_camera_selection()
        self._refresh_live_layout_state()

    def _visible_devices(self, devices: list) -> list:
        if getattr(self, "_embedded", False):
            return devices[:3]
        return devices

    # ------------------------------------------------------------------
    # Size mode
    # ------------------------------------------------------------------

    def _on_size_toggled(self, button: Gtk.ToggleButton, mode: str) -> None:
        if not button.get_active() or mode == self._size_mode:
            return
        cfg = _cfg.load()
        cfg[self._grid_size_config_key] = mode
        if not self._save_wall(lambda: _cfg.save(cfg), restore=self._set_size_button_state):
            return
        self._size_mode = mode
        self._rebuild_grid()
        self._refresh_live_layout_state()

    def _on_layout_toggled(self, button: Gtk.ToggleButton) -> None:
        was_editing = self._layout_editing
        self._layout_editing = button.get_active()
        if self._layout_editing:
            button.set_icon_name("document-save-symbolic")
            button.set_tooltip_text("Save camera layout")
        else:
            button.set_icon_name("view-list-symbolic")
            button.set_tooltip_text("Edit camera layout")
            if was_editing:
                self._save_camera_order()

        for tile in self._cards.values():
            tile.refresh_activation()

    # ------------------------------------------------------------------
    # Drag-and-drop reorder
    # ------------------------------------------------------------------

    def _on_reorder(self, src_id: int, dst_id: int) -> None:
        """Move the tile for *src_id* to the position of *dst_id*."""
        visible = iter(_reorder_ids(self._order, set(self._cards), src_id, dst_id))
        self._order = [next(visible) if key in self._cards else key for key in self._order]
        self._rebuild_grid()

    def _move_camera_by(self, device_id: int, offset: int) -> None:
        visible = [identity for identity in self._order if identity in self._cards]
        target = visible.index(device_id) + offset
        if 0 <= target < len(visible):
            self._on_reorder(device_id, visible[target])
            self._cards[device_id].grab_focus()

    def _save_camera_order(self) -> None:
        if getattr(self, "_embedded", False):
            return
        cfg = _cfg.load()
        cfg[self._camera_order_config_key] = self._complete_order(keep_missing=True)
        if self._save_wall(lambda: _cfg.save(cfg), restore=self._restore_wall):
            self._refresh_live_layout_state()

    # ------------------------------------------------------------------
    # Public refresh
    # ------------------------------------------------------------------

    def refresh(self) -> None:
        """Re-fetch device list and repopulate the grid."""
        self._requested_controls = None
        self._refresh_density_control_labels()
        client = get_client()
        same_account = self._preference_generation == getattr(client, "_published_generation", None)
        if same_account and self._embedded:
            # Overview follows the most recently saved camera wall order.
            self._load_wall_preferences()
        if not same_account:
            # Discard an unfinished drag before changing account profiles.
            self._layout_editing = False
            self._layout_btn.set_active(False)
            self._load_wall_preferences()
            self._set_size_button_state()
        if client is None or not client.is_authenticated:
            self.deactivate_snapshot_updates()
            self._show_signed_out_state()
            return

        self._activate_snapshot_updates(client)
        self._inventory_retry.set_visible(False)
        self._receipt_at_load = client.camera_privacy.latest_receipt
        # A settings refresh is not a request to close or reopen any streams.
        reconcile = same_account and self._inventory_bound and self._monitoring_active
        self._devices_request_generation += 1
        generation = self._devices_request_generation
        if reconcile:
            self._rebuild_grid()
        else:
            self._inventory_bound = False
            self._status_page.set_title("Loading…")
            self._status_page.set_description("")
            self._status_page.set_visible(True)
            self._scroll.set_visible(False)
            self._clear_grid()
        self._update_monitoring_buttons()

        def read(cancel):
            if client is not get_client() or cancel.is_set():
                return None
            return client.refresh_devices(_SNAPSHOT_FAMILIES)

        def deliver(outcome):
            if client is not get_client():
                return
            if outcome.state is not ReadState.READY:
                if reconcile and generation == self._devices_request_generation:
                    show_toast(self, "Could not refresh cameras.")
                else:
                    self._show_fetch_error(outcome.message, generation)
            elif outcome.value is not None:
                self._populate_devices(outcome.value, generation, reconcile=reconcile)

        self._inventory_reads.start(read, deliver)

    def _show_signed_out_state(self) -> None:
        self._inventory_retry.set_visible(False)
        self._inventory_bound = False
        self._devices_request_generation += 1
        self._layout_editing = False
        self._layout_btn.set_active(False)
        self._clear_grid()
        self._devices = []
        self._snapshot_cache.clear()
        self._obscured_previews.clear()
        self._monitoring_active = False
        self._rebuild_live_camera_selection([])
        self._refresh_live_layout_state()
        self._show_empty_monitoring_inspector()
        self._status_page.set_title("Not signed in")
        self._status_page.set_description(
            "You are not signed into your Ring account. To view camera feeds, please sign in"
            " to your Ring account."
        )
        self._status_page.set_visible(True)
        self._scroll.set_visible(False)

    # ------------------------------------------------------------------
    # Data fetching
    # ------------------------------------------------------------------

    def _populate_devices(
        self, devices: list, generation: int | None = None, *, reconcile: bool = False
    ) -> bool:
        if generation is not None and generation != self._devices_request_generation:
            return GLib.SOURCE_REMOVE

        self._inventory_retry.set_visible(False)
        self._inventory_bound = True
        previous_selected_id = self._selected_device_id

        if not devices:
            self._devices = []
            self._clear_grid()
            self._snapshot_cache.clear()
            self._status_page.set_title("No cameras found")
            self._status_page.set_description("No Ring cameras are linked to your account.")
            self._status_page.set_visible(True)
            self._scroll.set_visible(False)
            self._obscured_previews.clear()
            self._monitoring_active = False
            self._rebuild_live_camera_selection([])
            self._show_empty_monitoring_inspector()
            self._refresh_live_layout_state()
            return GLib.SOURCE_REMOVE

        self._status_page.set_visible(False)
        self._scroll.set_visible(True)

        known = {did: i for i, did in enumerate(self._order)}
        ordered = sorted(
            devices,
            key=lambda d: (known.get(d.id, len(self._order)), device_names.display_name(d)),
        )
        self._devices = ordered
        visible_devices = self._visible_devices(ordered)
        # Layout changes keep shared tiles and release streams no longer in
        # the selection. Cleanup can synchronously update monitoring status.
        was_monitoring = self._monitoring_active
        selected_ids = set(self._current_live_camera_ids()) if was_monitoring else set()
        retained = {
            device.id
            for device in visible_devices
            if (reconcile or device.id in selected_ids)
            and device.id in self._cards
            and self._cards[device.id].device is device
        }
        self._clear_grid(retained)
        if reconcile:
            self._monitoring_active = bool(self._active_monitoring_stream_ids)
        for device in visible_devices:
            if device.id in retained:
                continue
            tile = CameraTile(
                device,
                on_reorder=self._on_reorder,
                move_by=self._move_camera_by,
                on_activate=self._on_tile_activated,
                on_play=self._show_live,
                on_camera_settings=self._show_camera_settings,
                is_layout_editing=lambda: self._layout_editing,
                live_monitoring=self._show_monitoring_controls,
                on_light_toggle=self._on_tile_light_toggle,
                on_siren_toggle=self._on_tile_siren_toggle,
                on_stream_status_changed=self._on_tile_stream_status_changed,
            )
            tile.update_ratio(self._size_mode)
            self._cards[device.id] = tile

            cached = self._snapshot_cache.get(device.id)
            if cached is not None:
                self._set_card_snapshot(device.id, cached)
        self._refresh_camera_privacy()
        for device in visible_devices:
            if device.id in retained and device.id in self._snapshot_cache:
                self._start_refresh_timer(device.id)
            else:
                self._queue_snapshot_load(device, restart_timer=True)

        self._order = self._complete_order(keep_missing=True)
        self._rebuild_grid()
        self._rebuild_live_camera_selection(ordered)
        self._refresh_live_layout_state()
        if self._show_monitoring_controls:
            selected = next(
                (device for device in visible_devices if int(device.id) == previous_selected_id),
                visible_devices[0],
            )
            request = getattr(self, "_requested_controls", None)
            self._requested_controls = None
            requested = request and request[0] == self._devices_request_generation
            if requested and any(camera is request[1] for camera in visible_devices):
                self._select_monitoring_camera(request[1], reveal=True)
            else:
                self._select_monitoring_camera(selected, reveal=False)
        # A newly discovered or replaced camera must not inherit an active stream.
        if (
            not reconcile
            and self._show_monitoring_controls
            and not requested
            and (was_monitoring or _cfg.load().get("live_monitoring_autostart", False))
        ):
            if self._can_start_live_monitoring():
                self._monitoring_active = True
                self._start_selected_monitoring_streams()
            else:
                self._monitoring_active = False
            self._update_monitoring_buttons()
            self._refresh_monitoring_inspector()

        return GLib.SOURCE_REMOVE

    def _show_fetch_error(self, message: str, generation: int | None = None) -> bool:
        if generation is not None and generation != self._devices_request_generation:
            return GLib.SOURCE_REMOVE

        self._inventory_retry.set_visible(True)
        self._status_page.set_title("Failed to load cameras")
        self._status_page.set_description(message)
        self._status_page.set_visible(True)
        self._scroll.set_visible(False)
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # Snapshot loading
    # ------------------------------------------------------------------

    def _queue_snapshot_load(
        self,
        device,
        event=None,
        *,
        restart_timer: bool = False,
    ) -> None:
        if not self._snapshot_updates_active:
            return
        if not self._preview_visible():
            if restart_timer:
                self._start_refresh_timer(int(device.id), deferred=True)
            return
        if camera_privacy.acquire_current(device, "preview") is None:
            self._refresh_camera_privacy()
            if restart_timer:
                self._start_refresh_timer(int(device.id))
            return
        device_id = int(device.id)
        generation = self._snapshot_generation
        if restart_timer:
            self._snapshot_restart_timer_ids.add(device_id)
        if device_id in self._snapshot_inflight_generations:
            if event is not None or device_id not in self._snapshot_pending_events:
                self._snapshot_pending_events[device_id] = event
            return

        self._snapshot_inflight_generations[device_id] = generation
        cancel_event = getattr(self, "_snapshot_cancel_event", None)
        threading.Thread(
            target=self._load_snapshot_guarded,
            args=(device, event, generation, cancel_event),
            daemon=True,
        ).start()

    def _load_snapshot_guarded(
        self, device, event=None, generation: int = 0, cancel_event=None
    ) -> None:
        try:
            self._load_snapshot(device, event, generation, cancel_event=cancel_event)
        finally:
            GLib.idle_add(self._finish_snapshot_load, int(device.id), generation)

    def _load_snapshot(
        self, device, event=None, generation: int | None = None, *, cancel_event=None
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            return
        client = get_client()
        if client is None:
            return
        lease = camera_privacy.acquire_current(device, "preview")
        if lease is None:
            return

        def fetch(method, *args):
            if cancel_event is not None and cancel_event.is_set():
                return None
            kwargs = {"cancel_event": cancel_event} if cancel_event is not None else {}
            return getattr(client, method)(*args, **kwargs)

        attempts = []
        if event is not None:
            attempts.append(("event", "event_preview_for_device", (device, event)))
        attempts.append(("snapshot", "snapshot_for_device", (device,)))
        if self._show_monitoring_controls:
            attempts.append(("history", "last_event_frame_for_device", (device,)))

        for origin, method, args in attempts:
            if not camera_privacy.lease_is_current(lease):
                return
            try:
                image = fetch(method, *args)
            except Exception as exc:
                _log.debug("Preview fetch failed for camera %s: %s", device.id, exc)
                continue
            if cancel_event is not None and cancel_event.is_set():
                return
            if not image:
                continue
            if isinstance(image, CachedSnapshot):
                origin = "cache"
            preview = camera_privacy.CameraPreview(bytes(image), lease, origin=origin)
            obscured = _apply_preview_blur(preview.data) if self._show_monitoring_controls else None
            GLib.idle_add(self._set_card_snapshot, device.id, preview, generation, obscured)
            return
        _log.debug("No snapshot available for camera %s", device.id)

    def _set_card_snapshot(
        self,
        device_id: int,
        preview: camera_privacy.CameraPreview,
        generation: int | None = None,
        obscured: bytes | None = None,
    ) -> bool:
        if generation is not None and generation != self._snapshot_generation:
            return GLib.SOURCE_REMOVE
        tile = self._cards.get(device_id)
        lease = preview.lease
        if not camera_privacy.lease_is_current(lease) or (
            tile is not None and lease.device is not tile.device
        ):
            return GLib.SOURCE_REMOVE

        previous = self._snapshot_cache.get(device_id)
        if (
            preview.origin in {"cache", "history"}
            and previous is not None
            and previous.lease == lease
            and previous.data == preview.data
        ):
            # Repeated fallback reads are not evidence of a new capture.
            preview = camera_privacy.CameraPreview(
                previous.data, lease, previous.received_at, preview.origin
            )
        self._snapshot_cache[device_id] = preview
        if obscured is not None:
            self._obscured_previews[device_id] = camera_privacy.CameraPreview(obscured, lease)
        if tile is not None:
            tile.set_snapshot(preview.data, received_at=preview.received_at, origin=preview.origin)
            # Native dimensions are now known — update the AspectBox ratio.
            tile.update_ratio(self._size_mode)
            if getattr(self, "_embedded", False):
                tile._details_grid.set_visible(False)
        return GLib.SOURCE_REMOVE

    def _finish_snapshot_load(self, device_id: int, generation: int) -> bool:
        if (
            generation != self._snapshot_generation
            or self._snapshot_inflight_generations.get(device_id) != generation
        ):
            return GLib.SOURCE_REMOVE

        self._snapshot_inflight_generations.pop(device_id, None)
        pending_marker = object()
        pending_event = self._snapshot_pending_events.pop(device_id, pending_marker)
        restart_timer = device_id in self._snapshot_restart_timer_ids
        if pending_event is not pending_marker:
            tile = self._cards.get(device_id)
            if tile is not None:
                self._queue_snapshot_load(
                    tile.device,
                    pending_event,
                    restart_timer=restart_timer,
                )
                return GLib.SOURCE_REMOVE

        self._snapshot_restart_timer_ids.discard(device_id)
        if restart_timer and device_id in self._cards:
            self._start_refresh_timer(device_id)
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # FCM event → snapshot refresh
    # ------------------------------------------------------------------

    def _on_ring_event(self, event) -> None:
        if not self._snapshot_updates_active:
            return
        kind = normalized_event_kind(event)
        if kind not in ("ding", "motion"):
            return
        try:
            device_id = int(getattr(event, "doorbot_id", None))
        except (TypeError, ValueError):
            return
        if device_id not in self._cards:
            return
        tile = self._cards[device_id]
        _log.debug(
            "Refreshing snapshot for %s after %s event", device_names.ring_name(tile.device), kind
        )
        self._cancel_refresh_timer(device_id)
        self._queue_snapshot_load(tile.device, event, restart_timer=True)

    # ------------------------------------------------------------------
    # Tile activation → live stream
    # ------------------------------------------------------------------

    def _on_tile_activated(self, device) -> None:
        if self._show_monitoring_controls:
            self._select_monitoring_camera(device)
        else:
            self._show_live(device)

    def _on_tile_stream_status_changed(self, device, status: str) -> None:
        if self._selected_device_id == int(device.id):
            self._selected_status.set_label(status)
        if status in {"Stream failed", "Stream unavailable", "Stream stopped"}:
            self._sync_monitoring_activity()
            self._update_monitoring_buttons()

    def _show_live(self, device) -> None:
        tile = self._cards.get(int(device.id))
        if tile is not None:
            tile.stop_talking()
        if self._show_monitoring_controls and not _cfg.load().get(
            "live_monitoring_keep_streams_in_focus", False
        ):
            self._stop_monitoring_streams_except(device.id)
            self._update_monitoring_buttons()
        self._on_open_live_focus(
            device,
            "cameras" if self._show_monitoring_controls else "dashboard",
            cached
            if (cached := self._snapshot_cache.get(device.id)) is not None
            and cached.lease.device is device
            and camera_privacy.lease_is_current(cached.lease)
            else None,
        )

    def _on_tile_light_toggle(self, device, active: bool) -> None:
        client = get_client()
        device_id = int(device.id)
        tile = self._cards.get(device_id)
        if tile is None or tile.device is not device:
            return
        if client is not None and camera_lighting.view_for(client, device).needs_choice:
            tile._refresh_lighting()

            def selected(on):
                if (
                    get_client() is client
                    and self._cards.get(device_id) is tile
                    and tile.device is device
                ):
                    self._send_tile_light_command(client, device, tile, on)

            camera_lighting.choose_light_state(self, device, selected)
            return
        self._send_tile_light_command(client, device, tile, active)

    def _send_tile_light_command(self, client, device, tile, active):
        command_builder = getattr(client, "camera_light_command", None)
        if client is None or not callable(command_builder):
            self._finish_tile_light_command(
                device,
                active,
                RuntimeError("Light control is unavailable"),
                tile,
            )
            return
        if tile is not None and tile._light_btn is not None:
            tile._light_btn.set_sensitive(False)
        try:
            command = command_builder(device, active)
        except Exception as exc:
            self._finish_tile_light_command(device, active, exc, tile)
            return
        device_commands.submit_observed(
            client,
            command,
            lambda error: self._finish_tile_light_command(
                device,
                active,
                error,
                tile,
                client=client,
            ),
        )

    def _finish_tile_light_command(
        self,
        device,
        requested_active: bool,
        error: Exception | None,
        expected_tile=None,
        *,
        client=None,
    ) -> bool:
        if client is not None and get_client() is not client:
            return GLib.SOURCE_REMOVE
        tile = self._cards.get(int(device.id))
        if expected_tile is not None and tile is not expected_tile:
            tile = None
        if tile is not None and tile._light_btn is not None:
            tile._light_btn.set_sensitive(True)
            tile._light_btn.handler_block_by_func(tile._on_light_toggled)
            tile._light_btn.set_active(
                camera_lighting.view_for(client or get_client(), device).button_active
            )
            tile._light_btn.handler_unblock_by_func(tile._on_light_toggled)
            tile._refresh_light_icon()
        if error is not None and tile is not None:
            action = "turn on" if requested_active else "turn off"
            self._present_device_command_error(
                (
                    "Light request uncertain"
                    if getattr(error, "possibly_sent", False)
                    else f"Could not {action} light"
                ),
                device,
                error,
            )
        return GLib.SOURCE_REMOVE

    def _on_tile_siren_toggle(self, device) -> None:
        client = get_client()
        if device_commands.command_state.siren_active(client, device):
            self._set_siren(device, 0, client=client)
            return

        dialog = Adw.AlertDialog(
            heading="Activate Siren?",
            body=f"Activate siren for {device_names.display_name(device)}?",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("stop", "Stop Siren")
        dialog.add_response("activate", "Activate")
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("activate", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", self._on_siren_confirmed, device, client)
        root = self.get_root()
        dialog.present(root if isinstance(root, Gtk.Window) else self)

    def _on_siren_confirmed(self, _dialog, response: str, device, client) -> None:
        tile = self._cards.get(int(device.id))
        if (
            response in {"activate", "stop"}
            and client is not None
            and get_client() is client
            and tile is not None
            and tile.device is device
        ):
            self._set_siren(device, 30 if response == "activate" else 0, client=client)

    def _set_siren(self, device, duration: int, *, client=None) -> None:
        if client is None:
            client = get_client()
        tile = self._cards.get(int(device.id))
        if client is None:
            self._finish_tile_siren_command(
                device,
                duration,
                RuntimeError("Siren control is unavailable"),
                tile,
            )
            return
        # Keep Stop available during a delayed or uncertain activation.
        command = device_commands.command_state.camera_siren(
            client, device, duration, client._published_generation
        )
        device_commands.submit_observed(
            client,
            command,
            lambda error: self._finish_tile_siren_command(
                device,
                duration,
                error,
                tile,
                client=client,
            ),
        )

    def _finish_tile_siren_command(
        self,
        device,
        duration: int,
        error: Exception | None,
        expected_tile=None,
        *,
        client=None,
    ) -> bool:
        if client is not None and get_client() is not client:
            return GLib.SOURCE_REMOVE
        tile = self._cards.get(int(device.id))
        if expected_tile is not None and tile is not expected_tile:
            tile = None
        if tile is not None and tile._siren_btn is not None:
            tile._siren_btn.set_sensitive(True)
            device_commands.refresh_siren_control(tile, client, device)
        if error is not None and tile is not None:
            heading = "Could not stop siren" if duration == 0 else "Could not activate siren"
            self._present_device_command_error(heading, device, error)
        return GLib.SOURCE_REMOVE

    def _present_device_command_error(self, heading: str, device, error: Exception) -> None:
        _log.warning("%s for %s: %s", heading, device_names.ring_name(device), error)
        summary = device_commands.command_failure_summary(device_names.display_name(device), error)
        dialog = Adw.AlertDialog(
            heading=heading,
            body=(f"{summary}\n\n{redact_text(error)}"),
        )
        dialog.add_response("close", "Close")
        root = self.get_root()
        dialog.present(root if isinstance(root, Gtk.Window) else self)

    def _show_camera_settings(self, device) -> None:
        root = self.get_root()
        app = root.get_application() if isinstance(root, Gtk.Window) else None
        window = CameraSettingsWindow(
            device,
            application=app,
            on_nickname_changed=self._refresh_device_names,
        )
        if isinstance(root, Gtk.Window):
            window.set_transient_for(root)
        window.present()

    def _refresh_device_names(self) -> None:
        for tile in self._cards.values():
            tile.refresh_display_name()

    def stop_live_monitoring(self) -> None:
        """Force-stop grid monitoring streams."""
        self._monitoring_active = False
        self._stop_monitoring_streams()
        self._update_monitoring_buttons()

    def _stop_monitoring_streams_except(self, keep_device_id: int) -> None:
        if not self._show_monitoring_controls:
            return
        for device_id, tile in self._cards.items():
            if device_id != keep_device_id:
                tile.stop_live_monitoring()
        self._active_monitoring_stream_ids = {
            device_id
            for device_id in self._active_monitoring_stream_ids
            if device_id == keep_device_id
        }

    def reattach_live_monitoring_sessions(self) -> None:
        """Reattach running sessions to grid tiles after leaving focused view."""
        if not self._show_monitoring_controls:
            return
        active_ids: set[int] = set()
        for device_id, tile in self._cards.items():
            session = _session_for_camera(tile.device)
            if session is not None and session.active and LIVE_MONITORING_OWNER in session.owners:
                tile.attach_existing_live_session()
                active_ids.add(device_id)
            else:
                tile.mark_live_monitoring_stopped()
        self._active_monitoring_stream_ids = active_ids
        self._monitoring_active = bool(active_ids)
        self._update_monitoring_buttons()

    def resume_after_focused(self) -> None:
        """Resume event updates without rebuilding and disconnecting reused streams."""
        client = get_client()
        if (
            client is None
            or not client.is_authenticated
            or not self._inventory_bound
            or self._preference_generation != getattr(client, "_published_generation", None)
        ):
            self.refresh()
            return
        self._activate_snapshot_updates(client)
        for device_id in self._cards:
            self._start_refresh_timer(device_id)
        self._refresh_monitoring_inspector()
        self._update_monitoring_buttons()

    def enforce_live_monitoring_limits(self) -> None:
        """Stop monitoring if current state exceeds the active stream cap."""
        if not self._show_monitoring_controls:
            return
        if not get_live_session_manager().enforce_limit(self._max_live_monitoring_streams()):
            self._monitoring_active = False
            self._active_monitoring_stream_ids.clear()
            self._rebuild_live_camera_selection(self._devices)
            return
        manager = get_live_session_manager()
        active_ids = {
            device_id
            for device_id in self._cards
            if (
                (session := manager.session_for(device_id)) is not None
                and session.active
                and LIVE_MONITORING_OWNER in session.owners
            )
        }
        self._active_monitoring_stream_ids = active_ids
        self._monitoring_active = bool(active_ids)
        if len(active_ids) > self._max_live_monitoring_streams() or (
            self._monitoring_active and not self._can_start_live_monitoring()
        ):
            _log.warning("Live Monitoring exceeded active max; stopping all streams")
            self.stop_live_monitoring()
        self._rebuild_live_camera_selection(self._devices)

    def on_page_hidden(self) -> None:
        """Apply page-exit live stream policy before navigating away."""
        self.deactivate_snapshot_updates()
        for tile in self._cards.values():
            tile.stop_talking()
        if self._show_monitoring_controls and not _cfg.load().get(
            "live_monitoring_continue_on_page_exit", False
        ):
            self.stop_live_monitoring()

    # ------------------------------------------------------------------
    # Fallback refresh timers
    # ------------------------------------------------------------------

    def _preview_visible(self) -> bool:
        if not self.get_mapped():
            return False
        root = self.get_root()
        surface = root.get_surface() if root else None
        hidden = Gdk.ToplevelState.MINIMIZED | getattr(Gdk.ToplevelState, "SUSPENDED", 0)
        return surface is not None and not (surface.get_state() & hidden)

    def _start_refresh_timer(self, device_id: int, *, deferred: bool = False) -> None:
        tile = self._cards.get(device_id)
        if not self._snapshot_updates_active or tile is None:
            return
        self._cancel_refresh_timer(device_id)
        # Deferred timers check visibility only until the page returns.
        seconds = 5 if deferred else 300 if camera_on_battery(tile.device) else 30
        source_id = GLib.timeout_add_seconds(seconds, self._fallback_refresh, device_id)
        self._refresh_timers[device_id] = source_id

    def _cancel_refresh_timer(self, device_id: int) -> None:
        source_id = self._refresh_timers.pop(device_id, None)
        if source_id is not None:
            GLib.source_remove(source_id)

    def _cancel_all_refresh_timers(self) -> None:
        for source_id in self._refresh_timers.values():
            GLib.source_remove(source_id)
        self._refresh_timers.clear()

    def _fallback_refresh(self, device_id: int) -> bool:
        if not self._snapshot_updates_active:
            self._refresh_timers.pop(device_id, None)
            return GLib.SOURCE_REMOVE
        tile = self._cards.get(device_id)
        if tile is None:
            self._refresh_timers.pop(device_id, None)
            return GLib.SOURCE_REMOVE
        _log.debug("Fallback snapshot refresh for %s", device_names.ring_name(tile.device))
        self._refresh_timers.pop(device_id, None)  # clear stale id before re-arming
        self._queue_snapshot_load(tile.device, restart_timer=True)
        return GLib.SOURCE_REMOVE

    def _activate_snapshot_updates(self, client) -> None:
        if self._event_client is not client:
            if self._event_client is not None:
                self._event_client.remove_event_callback(self._on_ring_event)
            client.add_event_callback(self._on_ring_event)
            self._event_client = client
        self._snapshot_updates_active = True

    def deactivate_snapshot_updates(self) -> None:
        """Stop hidden-page timers, event callbacks, and stale snapshot results."""
        self._snapshot_updates_active = False
        self._waiting_for_privacy.clear()
        if self._event_client is not None:
            self._event_client.remove_event_callback(self._on_ring_event)
            self._event_client = None
        self._devices_request_generation += 1
        if reads := getattr(self, "_inventory_reads", None):
            reads.cancel()
        self._snapshot_generation += 1
        self._cancel_snapshot_work()
        self._cancel_all_refresh_timers()
        self._snapshot_inflight_generations.clear()
        self._snapshot_pending_events.clear()
        self._snapshot_restart_timer_ids.clear()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def clear_cached_previews(self) -> None:
        """Discard both derivatives and reject queued pre-clear work."""
        self._snapshot_generation += 1
        self._cancel_snapshot_work()
        self._snapshot_cache.clear()
        self._obscured_previews.clear()
        self._snapshot_inflight_generations.clear()
        self._snapshot_pending_events.clear()
        self._snapshot_restart_timer_ids.clear()
        for device_id, tile in self._cards.items():
            tile.clear_snapshot()
            self._start_refresh_timer(device_id)

    def _clear_grid(self, retain: set[int] | None = None) -> None:
        self._snapshot_generation += 1
        self._cancel_snapshot_work()
        self._cancel_all_refresh_timers()
        self._snapshot_inflight_generations.clear()
        self._snapshot_pending_events.clear()
        self._snapshot_restart_timer_ids.clear()
        self._clear_inspector_controls()
        for device_id, tile in tuple(self._cards.items()):
            if retain and device_id in retain:
                continue
            tile.clear_snapshot()
            tile.cleanup()
            del self._cards[device_id]
        self._selected_device_id = None
        self._active_monitoring_stream_ids.intersection_update(self._cards)
        while (child := self._grid.get_first_child()) is not None:
            child.set_child(None)  # A focused FlowBoxChild may outlive removal.
            self._grid.remove(child)
        self._show_empty_monitoring_inspector()

    def _cancel_snapshot_work(self) -> None:
        previous = getattr(self, "_snapshot_cancel_event", None)
        if previous is not None:
            previous.set()
        self._snapshot_cancel_event = threading.Event()

    def _rebuild_grid(self) -> None:
        self._grid.set_max_children_per_line(
            3 if self._embedded else _density_columns(self._size_mode)
        )
        while (child := self._grid.get_first_child()) is not None:
            child.set_child(None)  # A focused FlowBoxChild may outlive removal.
            self._grid.remove(child)

        ordered_ids = [did for did in self._order if did in self._cards]

        for device_id in ordered_ids:
            tile = self._cards[device_id]
            # FlowBox wraps naturally when the available width cannot support
            # the selected density; it never squeezes camera controls away.
            tile.set_size_request(180 if self._size_mode == "small" else 260, -1)
            tile.update_ratio("medium" if self._embedded else self._size_mode)
            tile.set_compact_presentation(self._size_mode == "small")
            if self._embedded:
                tile._details_grid.set_visible(False)
            self._grid.append(tile)
            self._grid.get_last_child().set_focusable(False)
        self._update_tile_compactness(self._scroll.get_width())

    def _update_tile_compactness(self, grid_width: int) -> None:
        if grid_width <= 0:
            return
        maximum = 3 if getattr(self, "_embedded", False) else _density_columns(self._size_mode)
        minimum_width = 180 if self._size_mode == "small" else 260
        columns = min(maximum, max(1, (grid_width + 16) // (minimum_width + 22)))
        available = max(1, grid_width - 4 - (16 * max(0, columns - 1)))
        compact = self._size_mode == "small" or available / columns < 180
        for tile in self._cards.values():
            tile.set_compact_presentation(compact)
            if getattr(self, "_embedded", False):
                tile._details_grid.set_visible(False)
