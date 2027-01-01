"""A single camera tile, including aspect, preview, controls and drag handling."""

from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from halo_gtk import camera_lighting, camera_privacy, device_commands, device_names  # noqa: E402
from halo_gtk import config as _cfg  # noqa: E402
from halo_gtk.live_sessions import (  # noqa: E402
    LIVE_MONITORING_OWNER,
    StreamLimitExceeded,
    get_live_session_manager,
)
from halo_gtk.network_status import camera_network_status  # noqa: E402
from halo_gtk.power_status import camera_power_status  # noqa: E402
from halo_gtk.ring_client import get_client  # noqa: E402
from halo_gtk.ring_media import supports_ring_camera_intercom  # noqa: E402

_log = logging.getLogger(__name__)

# Default tile dimensions (16:9) before any snapshot is loaded.
_DEFAULT_NATIVE_W = 320
_DEFAULT_NATIVE_H = 180
_FIXED_TILE_W = 16.0
_FIXED_TILE_H = 9.0

# Density presets intentionally keep the persisted size names semantic. Saved
# layouts therefore remain compatible when users choose a denser camera wall.
_DENSITY_PRESETS: dict[str, dict[str, int]] = {
    "balanced": {"small": 4, "medium": 2, "large": 1},
    "dense": {"small": 5, "medium": 3, "large": 2},
}
_SIZE_MODES = _DENSITY_PRESETS["balanced"]

# Module-level drag state — safe for same-process DnD.
_dnd_src_id: int | None = None


def _density_columns(mode: str) -> int:
    preset = str(_cfg.load().get("camera_grid_density_preset", "balanced"))
    columns = _DENSITY_PRESETS.get(preset, _DENSITY_PRESETS["balanced"])
    return columns.get(mode, columns["medium"])


def _safe_device_text(device, attribute: str, fallback: str) -> str:
    try:
        value = getattr(device, attribute)
    except Exception:
        return fallback
    text = str(value or "").strip()
    return text or fallback


def _session_for_camera(device):
    """An old tile must never attach to or release a replacement camera by ID."""
    session = get_live_session_manager().session_for(device.id)
    return session if session is not None and session.device is device else None


# ---------------------------------------------------------------------------
# AspectBox — custom Gtk.Widget that enforces a fixed h:w ratio via measure()
# ---------------------------------------------------------------------------


class AspectBox(Gtk.Widget):
    """A single-child widget that enforces a height-for-width aspect ratio.

    The parent grid queries each child's natural size via measure() before it
    decides row heights. By returning a fixed h = w * _h_ratio from
    do_measure(VERTICAL, for_size=allocated_width) we guarantee all tiles in a
    row share the same height regardless of the image's native resolution.

    The inner Gtk.Picture is managed via set_parent / unparent (GTK4 custom
    widget pattern) and receives the full allocation in do_size_allocate.
    """

    def __init__(self) -> None:
        super().__init__()
        self._h_ratio: float = _FIXED_TILE_H / _FIXED_TILE_W
        self._picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN,
            can_shrink=True,
            hexpand=True,
            vexpand=True,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.FILL,
        )
        self._picture.set_parent(self)

    # ------------------------------------------------------------------
    # GTK4 vfunc overrides
    # ------------------------------------------------------------------

    def do_dispose(self) -> None:
        child = self._picture
        self._picture = None  # type: ignore[assignment]
        if child is not None:
            child.unparent()
        Gtk.Widget.do_dispose(self)

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: Gtk.Orientation, for_size: int) -> tuple[int, int, int, int]:
        """Return (minimum, natural, min_baseline, nat_baseline).

        HORIZONTAL: can shrink to 1 px; the grid controls the width.
        VERTICAL:   fixed height = for_size * _h_ratio so all row tiles
                    report the same height to the parent layout.
        """
        if orientation == Gtk.Orientation.HORIZONTAL:
            return (1, 1, -1, -1)
        # VERTICAL
        if for_size <= 0:
            return (1, 1, -1, -1)
        fixed_h = max(1, int(for_size * self._h_ratio))
        return (fixed_h, fixed_h, -1, -1)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        if self._picture is not None:
            self._picture.allocate(width, height, baseline, None)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_ratio(self, h_ratio: float) -> None:
        """Update the height:width ratio and trigger a remeasure."""
        self._h_ratio = max(h_ratio, 0.01)
        self.queue_resize()

    def set_paintable(self, paintable, description: str | None = None) -> None:
        if self._picture is not None:
            self._picture.set_paintable(paintable)
            self._picture.set_alternative_text(description)
            self._picture.set_tooltip_text(description)


# ---------------------------------------------------------------------------
# Camera tile widget
# ---------------------------------------------------------------------------


class CameraTile(Gtk.Frame):
    """A single camera tile in the camera grid."""

    def __init__(
        self,
        device,
        on_reorder,
        on_activate,
        on_camera_settings,
        is_layout_editing,
        *,
        live_monitoring: bool = False,
        on_play=None,
        move_by=None,
        on_light_toggle=None,
        on_siren_toggle=None,
        on_stream_status_changed=None,
    ) -> None:
        super().__init__()
        self.device = device
        self._on_reorder = on_reorder
        self._move_by = move_by
        self._on_activate = on_activate
        self._on_camera_settings = on_camera_settings
        self._is_layout_editing = is_layout_editing
        self._live_monitoring = live_monitoring
        self._intercom_supported = live_monitoring and supports_ring_camera_intercom(device)
        self._on_light_toggle = on_light_toggle
        self._on_siren_toggle = on_siren_toggle
        self._on_stream_status_changed = on_stream_status_changed
        self._native_w = _DEFAULT_NATIVE_W
        self._native_h = _DEFAULT_NATIVE_H
        self._size_mode = "medium"
        self._live_session = None
        self._live_active = False
        self._stream_start_failed = False
        self._volume = 0.0
        self._previous_volume = 1.0
        self.set_focusable(True)
        self.set_accessible_role(Gtk.AccessibleRole.BUTTON)
        self.set_hexpand(True)
        self.set_vexpand(False)
        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)

        # Snapshot age timer state.
        self._snapshot_loaded_at: float = 0.0
        self._displayed_obscured: bytes | None = None
        self._show_snapshot_timer = not live_monitoring
        self._timer_source_id: int | None = None

        self.add_css_class("card")
        self.add_css_class("camera-tile")
        self.add_css_class("halo-camera-card")
        self.set_overflow(Gtk.Overflow.HIDDEN)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(box)

        # AspectBox enforces the tile height via GTK4 measure().
        # The Gtk.Picture lives inside AspectBox, not directly in the tree.
        self.aspect_box = AspectBox()
        self.aspect_box.add_css_class("camera-picture")

        # Timer badge floats over the aspect_box.
        self._timer_label = Gtk.Label(
            css_classes=["caption", "numeric", "halo-preview-age"],
            halign=Gtk.Align.START,
            valign=Gtk.Align.START,
            margin_start=12,
            margin_top=12,
            ellipsize=Pango.EllipsizeMode.END,
            visible=False,
        )
        picture_overlay = Gtk.Overlay(hexpand=True)
        picture_overlay.set_child(self.aspect_box)
        picture_overlay.add_overlay(self._timer_label)
        self._motion_off_label = Gtk.Label(
            label="Motion Disabled",
            css_classes=["camera-overlay", "heading"],
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            visible=False,
        )
        picture_overlay.add_overlay(self._motion_off_label)
        self._live_container = Gtk.Box(hexpand=True, vexpand=True, visible=False)
        picture_overlay.add_overlay(self._live_container)

        self._stream_state_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=5,
            halign=Gtk.Align.START,
            valign=Gtk.Align.START,
            margin_top=12,
            margin_start=12,
            visible=False,
        )
        self._stream_state_box.add_css_class("camera-overlay")
        self._stream_state_box.set_tooltip_text("Selected for live monitoring")
        self._stream_state_icon = Gtk.Image.new_from_icon_name("media-playback-stop-symbolic")
        self._stream_state_label = Gtk.Label(
            label="Stream stopped",
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._stream_state_box.append(self._stream_state_icon)
        self._stream_state_box.append(self._stream_state_label)
        picture_overlay.add_overlay(self._stream_state_box)
        self._privacy_label = Gtk.Label(
            xalign=0,
            wrap=True,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.END,
            margin_start=12,
            margin_end=12,
            margin_bottom=12,
            css_classes=["caption", "camera-overlay"],
            visible=False,
        )
        picture_overlay.add_overlay(self._privacy_label)
        box.append(picture_overlay)

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        footer.add_css_class("camera-footer")
        footer.add_css_class("halo-camera-footer")
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_copy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, hexpand=True)
        self._name_label = Gtk.Label(
            label=device_names.display_name(device),
            xalign=0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._name_label.add_css_class("camera-name")
        self._model_label = Gtk.Label(
            label=_safe_device_text(device, "model", "Ring camera"),
            xalign=0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._model_label.add_css_class("dim-label")
        self._model_label.add_css_class("caption")
        title_copy.append(self._name_label)
        title_copy.append(self._model_label)
        title_row.append(title_copy)

        if not self._live_monitoring:
            self._settings_btn = Gtk.Button(
                icon_name="preferences-system-symbolic",
                tooltip_text="Camera Settings",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            self._settings_btn.connect("clicked", self._on_settings_clicked)
            title_row.append(self._settings_btn)
            self._open_btn = Gtk.Button(
                icon_name="go-next-symbolic",
                tooltip_text="Open live view",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            self._open_btn.connect("clicked", lambda *_args: self._on_activate(self.device))
            title_row.append(self._open_btn)
        else:
            self._settings_btn = None
            self._open_btn = Gtk.Button(
                icon_name="media-playback-start-symbolic",
                valign=Gtk.Align.CENTER,
                css_classes=["flat"],
            )
            self._open_btn.connect("clicked", lambda *_: (on_play or on_activate)(self.device))
            title_row.append(self._open_btn)
        self.refresh_display_name()
        footer.append(title_row)
        self._lighting_label = Gtk.Label(
            xalign=0,
            wrap=True,
            css_classes=["caption", "dim-label"],
            visible=device_commands.has_capability(device, "light"),
        )
        footer.append(self._lighting_label)

        self._network_icon = Gtk.Image(pixel_size=16, valign=Gtk.Align.CENTER)
        self._power_icon = Gtk.Image(pixel_size=16, valign=Gtk.Align.CENTER)
        self._network_value = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._power_value = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        motion_text = (
            "Motion alerts on"
            if getattr(device, "motion_detection", True)
            else "Motion detection off"
        )
        self._motion_value = Gtk.Label(
            label=motion_text,
            xalign=0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._details_grid = Gtk.Grid(
            column_spacing=14,
            row_spacing=7,
            column_homogeneous=True,
            visible=not self._live_monitoring,
        )
        self._details_grid.add_css_class("camera-details")
        self._details_grid.attach(
            self._detail_item(self._power_icon, self._power_value), 0, 0, 1, 1
        )
        self._details_grid.attach(
            self._detail_item(self._network_icon, self._network_value), 1, 0, 1, 1
        )
        motion_icon = Gtk.Image.new_from_icon_name("preferences-system-notifications-symbolic")
        motion_icon.set_pixel_size(16)
        motion_icon.add_css_class("dim-label")
        self._details_grid.attach(self._detail_item(motion_icon, self._motion_value), 0, 1, 2, 1)
        footer.append(self._details_grid)
        box.append(footer)

        self._update_power_status()
        self._update_network_status()
        if self._live_monitoring:
            self._live_controls = self._build_live_monitoring_controls()
        else:
            self._live_controls = None

        # Start the 1-second tick; it is a no-op while the timer label is hidden.
        self._timer_source_id = GLib.timeout_add_seconds(1, self._update_timer)

        # Hover state.
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: self.add_css_class("activatable"))
        motion.connect("leave", lambda *_: self.remove_css_class("activatable"))
        self.add_controller(motion)

        click = Gtk.GestureClick()
        click.connect("released", self._on_click_released)
        self.add_controller(click)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key)

        # Drag source — set module-level ID so the drop target can read it.
        drag_src = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        drag_src.connect("prepare", self._on_drag_prepare)
        drag_src.connect("drag-begin", self._on_drag_begin)
        self.add_controller(drag_src)

        # Drop target — accepts a string (the source device ID).
        drop_tgt = Gtk.DropTarget.new(str, Gdk.DragAction.MOVE)
        drop_tgt.connect("drop", self._on_drop)
        self.add_controller(drop_tgt)

    @staticmethod
    def _detail_item(icon: Gtk.Image, label: Gtk.Label) -> Gtk.Widget:
        item = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        icon.add_css_class("dim-label")
        item.append(icon)
        label.set_hexpand(True)
        item.append(label)
        return item

    def set_selected(self, selected: bool) -> None:
        if selected:
            self.add_css_class("selected")
        else:
            self.remove_css_class("selected")
        self.update_state([Gtk.AccessibleState.SELECTED], [int(selected)])

    def set_in_live_selection(self, in_selection: bool) -> None:
        if self._live_monitoring:
            self._stream_state_box.set_visible(in_selection)

    # ------------------------------------------------------------------
    # Ratio update — called by CamerasPage when mode or snapshot changes
    # ------------------------------------------------------------------

    def update_ratio(self, mode: str) -> None:
        """Update the measured display box for the active size mode."""
        self._size_mode = mode
        if _density_columns(mode) > 1:
            self.aspect_box.set_ratio(_FIXED_TILE_H / _FIXED_TILE_W)
        else:
            self.aspect_box.set_ratio(self._native_h / self._native_w)
        self._details_grid.set_visible(not self._live_monitoring and mode != "small")

    def set_compact_presentation(self, compact: bool) -> None:
        """Reduce tile chrome when the configured column count is physically tight."""
        self._model_label.set_visible(not compact)
        self._details_grid.set_visible(
            not compact and not self._live_monitoring and self._size_mode != "small"
        )
        if self._settings_btn is not None:
            self._settings_btn.set_visible(not compact)
        self._open_btn.set_visible(self._live_monitoring or not compact)

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    def clear_snapshot(self) -> None:
        self.aspect_box.set_paintable(None)
        self._displayed_obscured = None
        self._snapshot_loaded_at = 0.0
        self._timer_label.set_visible(False)

    def refresh_privacy(self, obscured: bytes | None = None) -> None:
        self._refresh_lighting()
        view = camera_privacy.current_view(self.device)
        motion_off = (
            self._live_monitoring and view.live_allowed is True and view.motion_allowed is False
        )
        self._motion_off_label.set_visible(motion_off)
        self._privacy_label.set_label(view.message)
        self._privacy_label.set_visible(view.reason != "allowed" and not motion_off)
        if view.preview_allowed is not True:
            fallback = obscured if motion_off else None
            if fallback is None or fallback is not self._displayed_obscured:
                self.clear_snapshot()
                if fallback is not None:
                    self.set_snapshot(fallback, origin="obscured")
                    self._displayed_obscured = fallback
        elif self._displayed_obscured is not None:
            self.clear_snapshot()
        if self._live_monitoring:
            if view.live_allowed is not True:
                self.stop_live_monitoring()
            elif view.audio_allowed is not True:
                self.stop_talking()
            self._set_stream_controls_sensitive(self._live_active)

    def set_snapshot(
        self, png_bytes: bytes, *, received_at: float | None = None, origin: str = "snapshot"
    ) -> None:
        """Update the thumbnail from raw PNG bytes (GTK main thread)."""
        description = {
            "obscured": "Motion disabled. Blurred earlier preview.",
            "history": "Earlier Ring event. Capture time may be much older.",
            "event": "Ring event preview. The image may have been captured earlier.",
            "cache": "Cached Ring image. Capture time is unknown.",
            "snapshot": "Camera snapshot.",
        }[origin]
        loaded = False
        try:
            texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(png_bytes))
            self._native_w = texture.get_width()
            self._native_h = texture.get_height()
            self.aspect_box.set_paintable(texture, description)
            self._displayed_obscured = None
            loaded = True
        except Exception as exc:
            _log.debug(
                "CameraTile.set_snapshot failed for %s: %s",
                device_names.ring_name(self.device),
                exc,
            )

        if not self._show_snapshot_timer or origin == "obscured":
            self._timer_label.set_visible(False)
        elif loaded:
            self._snapshot_loaded_at = (
                camera_privacy.privacy_time() if received_at is None else received_at
            )
            self._timer_label.set_tooltip_text(
                f"{description} Seconds since Halo received the image."
            )
            self._timer_label.set_visible(True)
            self._update_timer()

    # ------------------------------------------------------------------
    # Snapshot age timer
    # ------------------------------------------------------------------

    def _update_timer(self) -> bool:
        if self._live_monitoring:
            self._refresh_stream_state()
            return GLib.SOURCE_CONTINUE
        if not self._timer_label.get_visible():
            return GLib.SOURCE_CONTINUE
        elapsed = max(0, int(camera_privacy.privacy_time() - self._snapshot_loaded_at))
        self._timer_label.set_label(f"{elapsed}s")
        return GLib.SOURCE_CONTINUE

    def cleanup(self) -> None:
        self.stop_live_monitoring()
        if self._timer_source_id is not None:
            GLib.source_remove(self._timer_source_id)
            self._timer_source_id = None

    def refresh_display_name(self) -> None:
        display_name = device_names.display_name(self.device)
        self._name_label.set_label(display_name)
        self._open_btn.set_tooltip_text(f"Play {display_name} live")
        self._open_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"Play {display_name} live"]
        )
        self.refresh_activation()

    def refresh_activation(self):
        editing = self._is_layout_editing()
        action = (
            "Drag or use arrow keys to move this camera"
            if editing
            else "Show camera controls"
            if self._live_monitoring
            else "Open live view"
        )
        self._open_btn.set_sensitive(not editing)
        self.set_tooltip_text(action)
        self.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [f"{action} · {device_names.display_name(self.device)}"],
        )

    def _update_power_status(self) -> None:
        status = camera_power_status(self.device)
        self._power_icon.set_from_icon_name(status.icon_name)
        self._power_icon.set_tooltip_text(status.tooltip)
        self._power_value.set_label(status.tooltip)

    def _update_network_status(self) -> None:
        status = camera_network_status(self.device)
        self._network_icon.set_from_icon_name(status.icon_name)
        self._network_icon.set_tooltip_text(status.tooltip)
        self._network_value.set_label(status.tooltip)

    def _on_settings_clicked(self, *_):
        if self._on_camera_settings is not None:
            self._on_camera_settings(self.device)

    # ------------------------------------------------------------------
    # Live monitoring controls
    # ------------------------------------------------------------------

    def _build_live_monitoring_controls(self) -> Gtk.Widget:
        controls = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            halign=Gtk.Align.FILL,
        )

        from halo_gtk.talk_button import HoldToTalkButton

        self._mic_btn = HoldToTalkButton(lambda: self._live_session)
        self._mic_btn.add_css_class("command-button")
        self._mic_btn.set_hexpand(True)
        self._mic_btn.set_sensitive(False)
        self._mic_btn.set_visible(self._intercom_supported)
        controls.append(self._mic_btn)

        self._volume_btn = Gtk.ToggleButton(
            icon_name="audio-volume-muted-symbolic",
            tooltip_text="Unmute",
            css_classes=["flat"],
        )
        self._volume_btn.set_active(False)
        self._volume_btn.set_sensitive(False)
        self._volume_btn.connect("toggled", self._on_volume_toggled)
        controls.append(self._volume_btn)

        self._volume_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.05)
        self._volume_scale.set_value(0.0)
        self._volume_scale.set_draw_value(False)
        self._volume_scale.set_size_request(70, -1)
        self._volume_scale.set_hexpand(True)
        self._volume_scale.set_sensitive(False)
        self._volume_scale.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Camera volume"],
        )
        self._volume_scale.connect("value-changed", self._on_volume_changed)
        controls.append(self._volume_scale)

        if device_commands.has_capability(self.device, "light"):
            light_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            light_content.set_halign(Gtk.Align.CENTER)
            self._light_icon = Gtk.Image(pixel_size=20)
            light_content.append(self._light_icon)
            light_content.append(Gtk.Label(label="Light"))
            self._light_btn = Gtk.ToggleButton(child=light_content, tooltip_text="Camera light")
            self._light_btn.add_css_class("command-button")
            self._light_btn.set_hexpand(True)
            self._light_btn.set_active(
                camera_lighting.view_for(get_client(), self.device).button_active
            )
            self._light_btn.connect("toggled", self._on_light_toggled)
            self._refresh_light_icon()
            controls.append(self._light_btn)
        else:
            self._light_btn = None

        if device_commands.has_capability(self.device, "siren"):
            siren_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            siren_content.set_halign(Gtk.Align.CENTER)
            self._siren_icon = Gtk.Image.new_from_icon_name("alarm-symbolic")
            self._siren_icon.set_pixel_size(20)
            siren_content.append(self._siren_icon)
            self._siren_label = Gtk.Label(label="Siren…")
            siren_content.append(self._siren_label)
            self._siren_btn = Gtk.Button(child=siren_content, tooltip_text="Camera siren")
            self._siren_btn.add_css_class("command-button")
            self._siren_btn.add_css_class("siren-button")
            self._siren_btn.set_hexpand(True)
            self._siren_btn.connect("clicked", self._on_siren_clicked)
            controls.append(self._siren_btn)
        else:
            self._siren_btn = None

        return controls

    def start_live_monitoring(self, volume: float = 0.0, *, max_streams: int | None = None) -> bool:
        if not self._live_monitoring:
            return False
        if camera_privacy.current_view(self.device).live_allowed is not True:
            self.refresh_privacy()
            return False
        if self._live_active:
            session = _session_for_camera(self.device)
            if session is not None and session.active and LIVE_MONITORING_OWNER in session.owners:
                return True
            self._live_active = False
        self._stream_start_failed = False
        self._set_volume_state(volume)
        try:
            self._live_session = get_live_session_manager().acquire(
                self.device,
                owner=LIVE_MONITORING_OWNER,
                volume=volume,
                max_streams=max_streams,
            )
        except StreamLimitExceeded:
            raise
        except Exception as exc:
            _log.debug(
                "Failed to start monitoring stream for %s: %s",
                device_names.ring_name(self.device),
                exc,
            )
            self._stream_start_failed = True
            self._set_stream_state("Stream failed", "dialog-error-symbolic", "offline")
            return False
        self._live_session.attach_to(self._live_container)
        self._live_active = True
        self._set_stream_state("Connecting", "media-record-symbolic", "live")
        self._set_stream_controls_sensitive(True)
        return True

    def attach_existing_live_session(self) -> None:
        session = _session_for_camera(self.device)
        if session is None:
            self.mark_live_monitoring_stopped()
            return
        self._live_session = session
        self._set_volume_state(self._live_session.volume)
        self._live_session.attach_to(self._live_container)
        self._live_active = True
        self._live_container.set_visible(True)
        self._set_stream_state("Live", "media-record-symbolic", "live")
        self._set_stream_controls_sensitive(True)

    def mark_live_monitoring_stopped(self) -> None:
        self.stop_talking()
        self._stream_start_failed = False
        self._live_session = None
        self._live_container.set_visible(False)
        self._live_active = False
        self._set_stream_state("Stream stopped", "media-playback-stop-symbolic", "snapshot")
        self._set_stream_controls_sensitive(False)

    def stop_live_monitoring(self) -> None:
        if not self._live_monitoring:
            return
        self.stop_talking()
        if _session_for_camera(self.device) is not None:
            get_live_session_manager().release(self.device.id, owner=LIVE_MONITORING_OWNER)
        self.mark_live_monitoring_stopped()

    def stop_talking(self) -> None:
        """Stop talkback owned by this tile before its control is hidden or released."""
        if hasattr(self, "_mic_btn"):
            self._mic_btn.release()

    def _set_stream_controls_sensitive(self, sensitive: bool) -> None:
        if not hasattr(self, "_mic_btn"):
            return
        privacy = camera_privacy.current_view(self.device)
        audio = sensitive and privacy.live_allowed is True and privacy.audio_allowed is True
        self._mic_btn.set_sensitive(audio and self._intercom_supported)
        self._volume_btn.set_sensitive(audio)
        self._volume_scale.set_sensitive(audio)

    def _set_volume_state(self, value: float) -> None:
        volume = max(0.0, min(1.0, value))
        self._volume = volume
        if volume > 0:
            self._previous_volume = volume
        self._volume_btn.handler_block_by_func(self._on_volume_toggled)
        self._volume_btn.set_active(volume > 0)
        self._volume_btn.handler_unblock_by_func(self._on_volume_toggled)
        self._volume_btn.set_icon_name(
            "audio-volume-high-symbolic" if volume > 0 else "audio-volume-muted-symbolic"
        )
        self._volume_btn.set_tooltip_text("Mute" if volume > 0 else "Unmute")
        self._volume_scale.set_value(volume)
        if self._live_session is not None:
            self._live_session.set_volume(volume)

    def _on_volume_toggled(self, btn: Gtk.ToggleButton) -> None:
        if btn.get_active():
            restored = self._previous_volume if self._previous_volume > 0 else 1.0
            self._volume = restored
            self._volume_scale.set_value(restored)
            btn.set_icon_name("audio-volume-high-symbolic")
            btn.set_tooltip_text("Mute")
        else:
            self._previous_volume = max(self._volume_scale.get_value(), 0.05)
            self._volume = 0.0
            self._volume_scale.set_value(0.0)
            btn.set_icon_name("audio-volume-muted-symbolic")
            btn.set_tooltip_text("Unmute")
        if self._live_session is not None:
            self._live_session.set_volume(self._volume)

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        self._volume = scale.get_value()
        if self._live_session is not None:
            self._live_session.set_volume(self._volume)
        if self._volume > 0 and hasattr(self, "_volume_btn"):
            self._volume_btn.handler_block_by_func(self._on_volume_toggled)
            self._volume_btn.set_active(True)
            self._volume_btn.handler_unblock_by_func(self._on_volume_toggled)
            self._volume_btn.set_icon_name("audio-volume-high-symbolic")
            self._volume_btn.set_tooltip_text("Mute")

    def _on_light_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._refresh_light_icon()
        if self._on_light_toggle is not None:
            self._on_light_toggle(self.device, btn.get_active())

    def _on_siren_clicked(self, *_args) -> None:
        if self._on_siren_toggle is not None:
            self._on_siren_toggle(self.device)

    def _refresh_lighting(self) -> None:
        device_commands.refresh_siren_control(self, get_client(), self.device)
        if not device_commands.has_capability(self.device, "light"):
            return
        view = camera_lighting.view_for(get_client(), self.device)
        label = getattr(self, "_lighting_label", None)
        if label is not None:
            label.set_label(view.message)
        button = getattr(self, "_light_btn", None)
        if button is not None:
            button.handler_block_by_func(self._on_light_toggled)
            button.set_active(view.button_active)
            button.handler_unblock_by_func(self._on_light_toggled)
            button.set_sensitive(view.phase not in {"pending", "accepted"})
            self._refresh_light_icon()

    def _refresh_light_icon(self) -> None:
        if not hasattr(self, "_light_icon"):
            return
        self._light_icon.set_from_icon_name("display-brightness-symbolic")
        self._light_btn.set_tooltip_text(
            camera_lighting.view_for(get_client(), self.device).tooltip
        )

    def _set_stream_state(self, label: str, icon_name: str, style: str) -> None:
        changed = self._stream_state_label.get_label() != label
        self._stream_state_label.set_label(label)
        self._stream_state_icon.set_from_icon_name(icon_name)
        for css_class in ("state-live", "state-snapshot", "state-offline"):
            self._stream_state_box.remove_css_class(css_class)
        self._stream_state_box.add_css_class(f"state-{style}")
        if changed and self._on_stream_status_changed is not None:
            self._on_stream_status_changed(self.device, label)

    def _refresh_stream_state(self) -> None:
        session = _session_for_camera(self.device)
        owned = session is not None and LIVE_MONITORING_OWNER in session.owners
        if owned and session.active:
            state = getattr(session.state, "value", str(session.state))
            if state == "waiting":
                self._set_stream_state(
                    "Waiting for camera to close", "content-loading-symbolic", "live"
                )
            elif state == "recovering":
                self._set_stream_state("Waiting for video", "content-loading-symbolic", "live")
            elif state == "active":
                self._set_stream_state("Live", "media-record-symbolic", "live")
            else:
                self._set_stream_state("Connecting", "media-record-symbolic", "live")
        elif owned:
            self.stop_talking()
            self._live_active = False
            self._set_stream_controls_sensitive(False)
            self._set_stream_state("Stream unavailable", "dialog-error-symbolic", "offline")
        elif self._stream_start_failed:
            self.stop_talking()
            self._live_active = False
            self._set_stream_controls_sensitive(False)
            self._set_stream_state("Stream failed", "dialog-error-symbolic", "offline")
        else:
            self.stop_talking()
            self._live_active = False
            self._set_stream_controls_sensitive(False)
            self._set_stream_state("Stream stopped", "media-playback-stop-symbolic", "snapshot")

    # ------------------------------------------------------------------
    # Drag source
    # ------------------------------------------------------------------

    def _on_drag_prepare(self, source, x, y):
        if not self._is_layout_editing():
            return None
        global _dnd_src_id
        _dnd_src_id = self.device.id
        return Gdk.ContentProvider.new_for_value(str(self.device.id))

    def _on_drag_begin(self, source, drag) -> None:
        paintable = Gtk.WidgetPaintable.new(self)
        source.set_icon(paintable, 0, 0)

    # ------------------------------------------------------------------
    # Drop target
    # ------------------------------------------------------------------

    def _on_drop(self, target, value, x, y) -> bool:
        if not self._is_layout_editing():
            return False
        global _dnd_src_id
        src_id = _dnd_src_id
        _dnd_src_id = None
        if src_id is None or src_id == self.device.id:
            return False
        self._on_reorder(src_id, self.device.id)
        return True

    def _on_click_released(
        self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float
    ) -> None:
        target = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        if isinstance(target, Gtk.Button) or (
            target and target.get_ancestor(Gtk.Button) is not None
        ):
            return
        if n_press == 1 and not self._is_layout_editing():
            self._on_activate(self.device)

    def _on_key_pressed(self, _controller, keyval: int, _keycode: int, _state) -> bool:
        if _controller is not None and not self.has_focus():
            return False
        if self._is_layout_editing() and self._move_by is not None:
            offsets = {Gdk.KEY_Left: -1, Gdk.KEY_Up: -1, Gdk.KEY_Right: 1, Gdk.KEY_Down: 1}
            if keyval in offsets:
                self._move_by(self.device.id, offsets[keyval])
                return True
        if keyval in {Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space}:
            if not self._is_layout_editing():
                self._on_activate(self.device)
            return True
        return False
