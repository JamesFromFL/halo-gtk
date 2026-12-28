"""Activity timeline with adaptive event details and GStreamer playback."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import weakref
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import gi

gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, GLib, Gst, Gtk, Pango  # noqa: E402

from halo_gtk import activity_icons, device_names, favorites, media_paths, save_jobs  # noqa: E402
from halo_gtk import config as _cfg  # noqa: E402
from halo_gtk.display_time import clock_label  # noqa: E402
from halo_gtk.http_download import DownloadError, async_download_https  # noqa: E402
from halo_gtk.ring_client import RingClient, get_client  # noqa: E402
from halo_gtk.ring_events import normalized_event_kind  # noqa: E402
from halo_gtk.timeline import TimelineModel  # noqa: E402
from halo_gtk.zoom_view import (  # noqa: E402
    ZOOM_MAX,
    ZOOM_MIN,
    ZOOM_STEP,
    ZoomPaintableView,
)

_log = logging.getLogger(__name__)

_EVENT_FILTERS = [
    ("answered_ring", "Answered Ring"),
    ("missed_ring", "Missed Ring"),
    ("motion", "Motion"),
    ("live_view", "Live View"),
    ("linked_motion", "Linked Motion"),
    ("package", "Package Detected"),
]
_TAG_FILTERS = [
    ("favorite", "Favorited"),
    ("person", "Person Detected"),
    ("vehicle", "Vehicle Detected"),
]

_HISTORY_PAGE_LIMIT = 50
_HISTORY_DEVICE_FAMILIES = frozenset({"doorbots", "authorized_doorbots", "stickup_cams"})
_MIN_UTC_DATETIME = datetime.min.replace(tzinfo=UTC)

_BACKEND_KIND_FILTERS = {
    "answered_ring": "ding",
    "missed_ring": "ding",
    "motion": "motion",
    "package": "motion",
    "person": "motion",
    "vehicle": "motion",
    "live_view": "on_demand",
    "linked_motion": "on_demand_link",
}


def _normalized_event_datetime(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    try:
        return value.astimezone(UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _event_sort_key(event: dict) -> datetime:
    return _normalized_event_datetime(event.get("created_at")) or _MIN_UTC_DATETIME


def _event_datetime_label(dt: object) -> str:
    dt = _normalized_event_datetime(dt)
    if dt is None:
        return ""
    local_dt = dt.astimezone()
    return local_dt.strftime("%A, %B %d").replace(" 0", " ") + ", " + clock_label(local_dt)


def _event_list_time_parts(dt: object) -> tuple[str, str]:
    dt = _normalized_event_datetime(dt)
    if dt is None:
        return "", ""
    local_dt = dt.astimezone()
    today = datetime.now().astimezone().date()
    event_date = local_dt.date()
    if event_date == today:
        date_label = "Today"
    elif event_date == today - timedelta(days=1):
        date_label = "Yesterday"
    else:
        date_label = local_dt.strftime("%a, %b %d").replace(" 0", " ")
    return date_label, _time_label(local_dt)


def _time_label(dt: datetime) -> str:
    return clock_label(dt)


def _set_activity_image(image: Gtk.Image, event: dict | None) -> None:
    image.set_from_icon_name(activity_icons.activity_icon_name(event))


def _filter_icon_event(key: str) -> dict:
    return {
        "answered_ring": {"kind": "ding", "answered": True},
        "missed_ring": {"kind": "ding", "answered": False},
        "motion": {"kind": "motion"},
        "live_view": {"kind": "on_demand"},
        "linked_motion": {"kind": "on_demand_link"},
        "package": {"kind": "motion", "cv_properties": {"detection_type": "package_delivery"}},
        "favorite": {"kind": "favorite", "_is_local_favorite": True},
        "person": {"kind": "motion", "cv_properties": {"detection_type": "human"}},
        "vehicle": {"kind": "motion", "cv_properties": {"detection_type": "vehicle"}},
    }.get(key, {"kind": "motion"})


def _devices_with_history_events(devices: list, events: list[dict]) -> list:
    event_devices = {
        id(event.get("_device")) for event in events if event.get("_device") is not None
    }
    return [device for device in devices if id(device) in event_devices]


def _history_filter_devices(devices: list) -> list:
    """Return devices that belong in the camera event-history selector."""
    camera_devices = [
        device
        for device in devices
        if (getattr(device, "family", None) or "other") in _HISTORY_DEVICE_FAMILIES
    ]
    if camera_devices:
        return camera_devices
    return devices


def _matches_history_target(event, camera_id, event_id):
    if event_id is None or camera_id is None or event.get("id") is None:
        return False
    device_id = getattr(event.get("_device"), "id", event.get("device_id"))
    return str(device_id) == str(camera_id) and str(event["id"]) == str(event_id)


def _event_matches_device(event: dict, device) -> bool:
    event_device = event.get("_device")
    if event_device is not None:
        return event_device is device

    event_device_id = event.get("device_id")
    device_id = getattr(device, "id", None)
    if event_device_id is None or device_id is None:
        return False
    return str(event_device_id) == str(device_id)


def _merge_favorite_events(remote_events: list[dict], local_events: list[dict]) -> list[dict]:
    """Merge favorites once, preferring an archived local copy when available."""
    merged: list[dict] = []
    positions: dict[str, int] = {}
    for event in remote_events:
        favorite_id = favorites.favorite_id_for_event(event)
        if favorite_id is None:
            merged.append(event)
            continue
        if favorite_id in positions:
            continue
        positions[favorite_id] = len(merged)
        merged.append(event)

    for event in local_events:
        favorite_id = event.get("_favorite_id") or favorites.favorite_id_for_event(event)
        if favorite_id is None:
            merged.append(event)
            continue
        key = str(favorite_id)
        index = positions.get(key)
        if index is None:
            positions[key] = len(merged)
            merged.append(event)
        else:
            merged[index] = event
    return merged


# ---------------------------------------------------------------------------
# GStreamer-based video player widget
# ---------------------------------------------------------------------------


class _VideoPlayer(Gtk.Box):
    """Simple GStreamer playbin player with gtk4paintablesink."""

    def __init__(
        self,
        *,
        on_previous=None,
        on_next=None,
        on_finished=None,
        on_retry=None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self._on_previous = on_previous
        self._on_next = on_next
        self._on_finished = on_finished
        self._on_retry = on_retry
        self._loaded_uri = None
        self._updating_position = False
        self._duration_ns: int = -1
        self._playback_generation = 0
        self._poll_id: int | None = None
        self._seeking = False
        self._muted = False
        self._last_volume = 1.0
        self._fullscreen_window: Gtk.Window | None = None
        self._zoom = 1.0
        self._drag_start_x = 0.0
        self._drag_start_y = 0.0
        # Initialise to None so _build_ui() can safely check even if
        # _build_pipeline() returns early due to a missing GStreamer element.
        self._player: Gst.Element | None = None
        self._bus: Gst.Bus | None = None
        self._bus_handlers: list[int] = []
        self._paintable = None
        self._build_pipeline()
        self._build_ui()

    def _build_pipeline(self) -> None:
        self._player = Gst.ElementFactory.make("playbin", "player")
        if self._player is None:
            _log.warning("playbin not available")
            return

        # Connect gtk4paintablesink directly as the video sink.  Avoid wrapping
        # it in a videorate bin — the hard 30 fps cap caused playbin to stall on
        # recordings whose timestamps don't align with the pipeline clock,
        # resulting in the first frame being displayed but never advanced.
        # playbin's own internal queue and decodebin handle frame pacing.
        video_sink = Gst.ElementFactory.make("gtk4paintablesink", "vsink")
        if video_sink is None:
            _log.warning("gtk4paintablesink not available")
            return

        video_sink.set_property("sync", True)
        self._paintable = video_sink.get_property("paintable")
        self._player.set_property("video-sink", video_sink)

        self._bus = self._player.get_bus()
        self._bus.add_signal_watch()
        self._bus_handlers.extend(
            [
                self._bus.connect("message::eos", self._on_eos),
                self._bus.connect("message::error", self._on_bus_error),
                self._bus.connect("message::duration-changed", self._on_duration_changed),
            ]
        )

    def _build_ui(self) -> None:
        overlay = Gtk.Overlay(hexpand=True, vexpand=True)
        video_frame = Gtk.AspectFrame(
            ratio=16 / 9,
            obey_child=False,
            hexpand=True,
        )
        video_frame.add_css_class("video-frame")
        video_frame.set_overflow(Gtk.Overflow.HIDDEN)
        video_frame.set_child(overlay)
        self.append(video_frame)

        if self._paintable is not None:
            self._video_view = ZoomPaintableView()
            self._video_view.set_paintable(self._paintable)

            drag = Gtk.GestureDrag()
            drag.connect("drag-begin", self._on_drag_begin)
            drag.connect("drag-update", self._on_drag_update)
            self._video_view.add_controller(drag)

            scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
            scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            scroll.connect("scroll", self._on_scroll)
            self._video_view.add_controller(scroll)

            video_widget = self._video_view
        else:
            self._video_view = None
            video_widget = Gtk.Label(label="Video unavailable")

        overlay.set_child(video_widget)

        self._placeholder = Gtk.Label(
            label="Select an event to begin playback",
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            justify=Gtk.Justification.CENTER,
            css_classes=["dim-label", "title-4"],
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        message_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        message_box.append(self._placeholder)
        self._retry_btn = Gtk.Button(label="Retry", visible=False, halign=Gtk.Align.CENTER)
        self._retry_btn.connect("clicked", self._retry_recording)
        message_box.append(self._retry_btn)
        overlay.add_overlay(message_box)

        # Playback progress.
        progress_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=6,
            margin_start=12,
            margin_end=12,
        )
        self.append(progress_row)

        self._scrubber = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.001)
        self._scrubber.set_draw_value(False)
        self._scrubber.set_hexpand(True)
        self._scrubber.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Playback position"],
        )
        # GTK4: use GestureClick instead of the removed button-press/release-event signals.
        press_gesture = Gtk.GestureClick.new()
        press_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        press_gesture.connect("pressed", lambda *_: setattr(self, "_seeking", True))
        press_gesture.connect("released", lambda *_: self._on_scrubber_released())
        press_gesture.connect("cancel", lambda *_: setattr(self, "_seeking", False))
        self._scrubber.add_controller(press_gesture)
        self._scrubber.connect("value-changed", self._on_scrubber_changed)
        self._scrubber.set_sensitive(False)
        progress_row.append(self._scrubber)

        self._time_label = Gtk.Label(
            label="0:00 / --:--",
            css_classes=["caption", "dim-label"],
            xalign=1,
            width_request=88,
        )
        progress_row.append(self._time_label)

        # Primary transport stays centered at every width.
        ctrl_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            halign=Gtk.Align.CENTER,
            margin_bottom=6,
        )
        self.append(ctrl_box)

        def _btn(icon, tip, cb):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat"])
            b.connect("clicked", cb)
            ctrl_box.append(b)
            return b

        _btn("media-skip-backward-symbolic", "Previous event", self._on_previous_clicked)
        self._play_btn = _btn("media-playback-start-symbolic", "Play / Pause", self._on_play_pause)
        self._play_btn.set_sensitive(False)
        _btn("media-skip-forward-symbolic", "Next event", self._on_next_clicked)

        # Viewing controls wrap into two lines on compact windows.
        viewing_controls = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=2,
            row_spacing=6,
            column_spacing=12,
            margin_bottom=8,
            margin_start=12,
            margin_end=12,
            hexpand=True,
        )
        self.append(viewing_controls)

        zoom_box = Gtk.Box(css_classes=["linked"], spacing=0, halign=Gtk.Align.START)
        zoom_out = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Zoom out")
        zoom_out.connect("clicked", lambda *_: self._set_zoom(self._zoom - ZOOM_STEP))
        zoom_box.append(zoom_out)
        self._zoom_label = Gtk.Label(label="100%", width_request=54)
        zoom_box.append(self._zoom_label)
        zoom_in = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Zoom in")
        zoom_in.connect("clicked", lambda *_: self._set_zoom(self._zoom + ZOOM_STEP))
        zoom_box.append(zoom_in)
        reset = Gtk.Button(icon_name="zoom-fit-best-symbolic", tooltip_text="Reset zoom")
        reset.connect("clicked", lambda *_: self._set_zoom(1.0))
        zoom_box.append(reset)
        viewing_controls.append(zoom_box)

        vol_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.START,
        )
        self._mute_btn = Gtk.Button(
            icon_name="audio-volume-high-symbolic",
            tooltip_text="Mute",
            css_classes=["flat"],
        )
        self._mute_btn.connect("clicked", self._on_mute_clicked)
        vol_box.append(self._mute_btn)
        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.05)
        self._vol_scale.set_value(1.0)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_size_request(80, -1)
        self._vol_scale.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Playback volume"],
        )
        self._vol_scale.connect("value-changed", self._on_volume_changed)
        vol_box.append(self._vol_scale)

        self._fullscreen_btn = Gtk.Button(
            icon_name="view-fullscreen-symbolic",
            tooltip_text="Fullscreen",
            css_classes=["flat"],
        )
        self._fullscreen_btn.connect("clicked", self._on_fullscreen_clicked)
        vol_box.append(self._fullscreen_btn)
        viewing_controls.append(vol_box)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_url(self, url: str) -> None:
        """Load and begin playing *url*."""
        self.load_uri(url)

    def load_file(self, path: Path) -> None:
        """Load and begin playing a local media file."""
        self.load_uri(path.resolve().as_uri())

    def load_uri(self, uri: str) -> None:
        """Load and begin playing *uri*."""
        self.stop()
        self._loaded_uri = uri
        if self._player is None:
            self.show_error("Recording playback is unavailable.")
            return
        self._player.set_property("uri", uri)
        if self._player.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.show_error()
            return
        self._play_btn.set_icon_name("media-playback-pause-symbolic")
        self._play_btn.set_sensitive(True)
        self._scrubber.set_sensitive(True)
        self._placeholder.set_visible(False)
        self._start_poll()

    def stop(self) -> None:
        self._loaded_uri = None
        self._playback_generation += 1
        self._stop_poll()
        if self._player is not None:
            self._player.set_state(Gst.State.NULL)
        self._duration_ns = -1
        self._seeking = False
        self._play_btn.set_icon_name("media-playback-start-symbolic")
        self._play_btn.set_sensitive(False)
        self._scrubber.set_sensitive(False)
        self._scrubber.set_value(0)
        self._update_time_label(0)
        self._retry_btn.set_visible(False)
        self._placeholder.set_label("Select an event to begin playback")
        self._placeholder.set_visible(True)

    def show_error(self, message="Could not play this recording.") -> None:
        uri = self._loaded_uri
        self.stop()
        self._loaded_uri = uri
        self._placeholder.set_label(message)
        self._retry_btn.set_visible(self._on_retry is not None or uri is not None)

    def _retry_recording(self, *_args) -> None:
        uri = self._loaded_uri
        self.stop()
        if self._on_retry is not None:
            self._on_retry()
        elif uri is not None:
            self.load_uri(uri)

    def deactivate(self) -> None:
        """Stop playback and close any detached fullscreen presentation."""
        self.stop()
        fullscreen_window = self._fullscreen_window
        if fullscreen_window is not None:
            self._fullscreen_window = None
            fullscreen_window.close()
            self.set_fullscreened(False)

    def do_unroot(self) -> None:
        self.deactivate()
        if self._video_view is not None:
            self._video_view.set_paintable(None)
        self._detach_bus_watch()
        Gtk.Box.do_unroot(self)

    def _detach_bus_watch(self) -> None:
        if self._bus is None:
            self._bus_handlers.clear()
            return
        if not self._bus_handlers:
            return
        for handler_id in self._bus_handlers:
            with suppress(TypeError, ValueError):
                self._bus.disconnect(handler_id)
        self._bus_handlers.clear()
        with suppress(Exception):
            self._bus.remove_signal_watch()

    def set_fullscreened(self, fullscreened: bool) -> None:
        if fullscreened:
            self._fullscreen_btn.set_icon_name("view-restore-symbolic")
            self._fullscreen_btn.set_tooltip_text("Exit fullscreen")
        else:
            self._fullscreen_btn.set_icon_name("view-fullscreen-symbolic")
            self._fullscreen_btn.set_tooltip_text("Fullscreen")

    def get_current_frame_png(self) -> bytes | None:
        """Grab the current video frame as PNG bytes via GStreamer sample."""
        if self._player is None:
            return None
        try:
            sample = self._player.emit("convert-sample", Gst.Caps.from_string("image/png"))
            if sample is None:
                return None
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                return None
            data = bytes(info.data)
            buf.unmap(info)
            if self._video_view is not None:
                return self._video_view.zoomed_frame_png(data)
            return data
        except Exception as exc:
            _log.debug("Frame capture failed: %s", exc)
            return None

    def _set_zoom(self, value: float) -> None:
        self._zoom = max(ZOOM_MIN, min(ZOOM_MAX, round(value, 1)))
        self._zoom_label.set_label(f"{round(self._zoom * 100)}%")
        if self._video_view is not None:
            self._video_view.set_zoom(self._zoom)
            if self._zoom <= 1.0:
                self._video_view.reset_pan()

    def _on_scroll(self, _controller, _dx: float, dy: float) -> bool:
        if dy < 0:
            self._set_zoom(self._zoom + ZOOM_STEP)
        elif dy > 0:
            self._set_zoom(self._zoom - ZOOM_STEP)
        return True

    def _on_drag_begin(self, _gesture, _x: float, _y: float) -> None:
        if self._video_view is None:
            return
        self._drag_start_x, self._drag_start_y = self._video_view.pan_origin()

    def _on_drag_update(self, _gesture, offset_x: float, offset_y: float) -> None:
        if self._video_view is None or self._zoom <= 1.0:
            return
        self._video_view.set_pan(self._drag_start_x + offset_x, self._drag_start_y + offset_y)

    # ------------------------------------------------------------------
    # Volume
    # ------------------------------------------------------------------

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        value = scale.get_value()
        if value > 0:
            self._last_volume = value
            self._muted = False
        if self._player is not None:
            # playbin exposes a native `volume` property (0.0 = muted, 1.0 = 100%).
            self._player.set_property("volume", value)
            self._player.set_property("mute", self._muted or value <= 0)
        self._update_mute_button()

    # ------------------------------------------------------------------
    # Playback controls
    # ------------------------------------------------------------------

    def _on_play_pause(self, *_) -> None:
        if self._player is None:
            return
        _, state, _ = self._player.get_state(0)
        if state == Gst.State.PLAYING:
            self._player.set_state(Gst.State.PAUSED)
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._stop_poll()
        else:
            self._player.set_state(Gst.State.PLAYING)
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
            self._start_poll()

    def _on_previous_clicked(self, *_) -> None:
        if self._on_previous is not None:
            self._on_previous()

    def _on_next_clicked(self, *_) -> None:
        if self._on_next is not None:
            self._on_next()

    def _on_fullscreen_clicked(self, *_) -> None:
        if self._fullscreen_window is not None:
            self._fullscreen_window.close()
            return
        if self._paintable is None:
            return

        root = self.get_root()
        window = Gtk.Window(title="Halo Video", decorated=False)
        if isinstance(root, Gtk.Window):
            window.set_transient_for(root)
            if app := root.get_application():
                window.set_application(app)

        picture = Gtk.Picture(
            paintable=self._paintable,
            content_fit=Gtk.ContentFit.CONTAIN,
            hexpand=True,
            vexpand=True,
        )
        window.set_child(picture)
        window.connect("close-request", self._on_fullscreen_close)

        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", self._on_fullscreen_key_pressed)
        window.add_controller(key_controller)

        self._fullscreen_window = window
        self.set_fullscreened(True)
        window.fullscreen()
        window.present()

    def _on_fullscreen_close(self, *_):
        self._fullscreen_window = None
        self.set_fullscreened(False)
        return False

    def _on_fullscreen_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        if keyval == Gdk.KEY_Escape and self._fullscreen_window is not None:
            self._fullscreen_window.close()
            return True
        return False

    def _on_mute_clicked(self, *_) -> None:
        self._muted = not self._muted
        if not self._muted and self._vol_scale.get_value() <= 0:
            self._vol_scale.set_value(self._last_volume or 1.0)
        if self._player is not None:
            self._player.set_property("mute", self._muted)
            self._player.set_property("volume", self._vol_scale.get_value())
        self._update_mute_button()

    def _update_mute_button(self) -> None:
        muted = self._muted or self._vol_scale.get_value() <= 0
        self._mute_btn.set_icon_name(
            "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"
        )
        self._mute_btn.set_tooltip_text("Unmute" if muted else "Mute")

    def _seek_to_ns(self, ns: int) -> None:
        if self._player is not None:
            self._player.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH, ns)

    def _get_position_ns(self) -> int:
        if self._player is None:
            return 0
        ok, pos = self._player.query_position(Gst.Format.TIME)
        return pos if ok else 0

    def _on_scrubber_changed(self, scale) -> None:
        if not self._updating_position and not self._seeking and self._duration_ns > 0:
            self._seek_to_ns(int(scale.get_value() * self._duration_ns))

    def _display_position(self, fraction) -> None:
        self._updating_position = True
        try:
            self._scrubber.set_value(fraction)
        finally:
            self._updating_position = False

    def _on_scrubber_released(self) -> None:
        self._seeking = False
        if self._duration_ns > 0:
            frac = self._scrubber.get_value()
            self._seek_to_ns(int(frac * self._duration_ns))

    # ------------------------------------------------------------------
    # GStreamer bus messages
    # ------------------------------------------------------------------

    def _on_eos(self, *_) -> None:
        GLib.idle_add(self._handle_eos, self._playback_generation)

    def _handle_eos(self, generation: int) -> bool:
        if generation != self._playback_generation:
            return GLib.SOURCE_REMOVE
        self._stop_poll()
        self._display_position(1.0)
        self._update_time_label(self._duration_ns if self._duration_ns > 0 else 0)
        self._play_btn.set_icon_name("media-playback-start-symbolic")
        if self._on_finished is not None:
            self._on_finished()
        return GLib.SOURCE_REMOVE

    def _on_bus_error(self, bus, msg) -> None:
        if self._loaded_uri is not None and not self._retry_btn.get_visible():
            err, _ = msg.parse_error()
            _log.warning("GStreamer recording playback failed (code %s)", err.code)
            self.show_error()

    def _on_duration_changed(self, *_) -> None:
        if self._player is None:
            return
        ok, dur = self._player.query_duration(Gst.Format.TIME)
        if ok and dur > 0:
            self._duration_ns = dur
            self._update_time_label(self._get_position_ns())

    # ------------------------------------------------------------------
    # Position polling — drives the scrubber during playback
    # ------------------------------------------------------------------

    def _start_poll(self) -> None:
        if self._poll_id is None:
            self._poll_id = GLib.timeout_add(500, self._poll_position)

    def _stop_poll(self) -> None:
        if self._poll_id is not None:
            GLib.source_remove(self._poll_id)
            self._poll_id = None

    def _poll_position(self) -> bool:
        """Query pipeline position every 500 ms and advance the scrubber."""
        if self._player is None:
            return GLib.SOURCE_REMOVE
        if self._seeking:
            return GLib.SOURCE_CONTINUE

        # Try to learn duration if it wasn't available at load time
        # (common for HTTP streams where Content-Length is returned after buffering).
        if self._duration_ns <= 0:
            ok, dur = self._player.query_duration(Gst.Format.TIME)
            if ok and dur > 0:
                self._duration_ns = dur

        ok, pos = self._player.query_position(Gst.Format.TIME)
        if ok and self._duration_ns > 0:
            self._display_position(pos / self._duration_ns)
            self._update_time_label(pos)

        return GLib.SOURCE_CONTINUE

    def _update_time_label(self, position_ns: int) -> None:
        total = self._duration_ns if self._duration_ns > 0 else None
        self._time_label.set_label(f"{self._format_time(position_ns)} / {self._format_time(total)}")

    @staticmethod
    def _format_time(value_ns: int | None) -> str:
        if value_ns is None or value_ns < 0:
            return "--:--"
        total_seconds = max(0, round(value_ns / Gst.SECOND))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


# ---------------------------------------------------------------------------
# History page
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordingSelection:
    """Keep immutable account, camera and clip identity through UI and worker handoffs."""

    client: RingClient
    generation: int
    device: object | None
    event_id: int | str | None
    local_path: str | None

    def current(self) -> bool:
        if self.local_path:
            archive = favorites.archive_directory()
            if (
                self.device is not None
                or archive is None
                or Path(self.local_path).parent != archive / "videos"
            ):
                return False
        return (
            self.client is not None
            and get_client() is self.client
            and self.client.recording_target_current(self.device, self.generation)
        )

    def url(self):
        if self.device is None or self.event_id is None or not self.current():
            return None
        return self.client.recording_url(self.device, self.event_id, self.generation)

    def matches(self, event: dict) -> bool:
        return (
            self.device is event.get("_device")
            and self.event_id == event.get("id")
            and self.local_path == event.get("_local_video_path")
            and self.current()
        )


def _dismiss_removal(page) -> None:
    dialog = getattr(page, "_removal_dialog", None)
    if dialog is not None:
        page._removal_dialog = None
        dialog.force_close()


def _cancel_history_fetch(page) -> None:
    if (cancel := getattr(page, "_history_cancel", None)) is not None:
        cancel.set()
        page._history_cancel = None


class HistoryPage(Gtk.Box):
    """Adw.NavigationSplitView — event list on left, player on right."""

    def __init__(self, on_title_change=None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self._on_title_change = on_title_change
        self._events: list = []
        self._devices: list = []
        self._device_options: list = []
        self._selected_device_id: int | None = None  # None = all cameras
        self._selected_device_index = 0
        self._pending_event_id: int | None = None
        self._current_event = None
        self._active_filter_keys: set[str] = set()
        self._staged_filter_keys: set[str] = set()
        self._filter_buttons: dict[str, Gtk.CheckButton] = {}
        self._history_seen_keys: set[tuple[int | None, int]] = set()
        self._history_older_than_by_device: dict[int, int] = {}
        self._history_exhausted_device_ids: set[int] = set()
        self._history_failed_device_ids: set[int] = set()
        self._history_client = None
        self._history_account_generation = None
        self._selection: RecordingSelection | None = None
        self._removal_dialog = None
        self._history_loading = False
        self._history_exhausted = False
        self._history_cancel: threading.Event | None = None
        self._history_request_generation = 0
        self._playback_request_generation = 0
        self._alarm_history_active = False
        self._build_ui()

    @property
    def split_view(self) -> Adw.NavigationSplitView:
        """Expose the adaptive list/detail container to the application window."""
        return self._nav_split

    def do_unroot(self) -> None:
        _dismiss_removal(self)
        self._alarm_history.deactivate(clear=True)
        _cancel_history_fetch(self)
        self._history_request_generation += 1
        self._playback_request_generation += 1
        self._history_loading = False
        self._player.stop()
        Gtk.Box.do_unroot(self)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        heading = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            margin_top=24,
            margin_bottom=16,
            margin_start=24,
            margin_end=24,
        )
        heading.append(Gtk.Label(label="Activity", xalign=0, css_classes=["halo-page-heading"]))
        heading.append(
            Gtk.Label(
                label="Review recordings and events from your home.",
                xalign=0,
                wrap=True,
                css_classes=["halo-page-subtitle"],
            )
        )
        self.append(heading)
        self._nav_split = Adw.NavigationSplitView(
            hexpand=True,
            vexpand=True,
            sidebar_width_fraction=0.4,
            min_sidebar_width=300,
            max_sidebar_width=480,
            margin_start=12,
            margin_end=12,
            margin_bottom=12,
        )
        self._mode_stack = Gtk.Stack(hexpand=True, vexpand=True)
        self._mode_stack.add_named(self._nav_split, "camera")
        self.append(self._mode_stack)

        # --- Sidebar navigation page ---
        self._sidebar_page = Adw.NavigationPage(title="Activity")
        self._nav_split.set_sidebar(self._sidebar_page)

        self._sidebar_stack = Gtk.Stack(hexpand=True, vexpand=True)
        self._sidebar_page.set_child(self._sidebar_stack)

        event_sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self._sidebar_stack.add_named(event_sidebar, "events")

        controls_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_start=8,
            margin_end=8,
            margin_bottom=8,
        )
        event_sidebar.append(controls_row)

        self._device_filter_popover = Gtk.Popover()
        self._device_filter_popover.set_size_request(280, -1)
        self._device_filter_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._device_filter_list.connect("row-activated", self._on_device_filter_row_activated)
        self._device_filter_list.set_margin_top(6)
        self._device_filter_list.set_margin_bottom(6)
        self._device_filter_popover.set_child(self._device_filter_list)

        self._device_filter_label = Gtk.Label(
            label="All Cameras",
            xalign=0,
            hexpand=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        device_filter_child = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        device_filter_child.append(Gtk.Image(icon_name="camera-video-symbolic"))
        device_filter_child.append(self._device_filter_label)
        device_filter_child.append(Gtk.Image(icon_name="pan-down-symbolic"))

        self._device_filter_button = Gtk.MenuButton(
            child=device_filter_child,
            popover=self._device_filter_popover,
            hexpand=True,
        )
        controls_row.append(self._device_filter_button)

        filter_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        filter_btn_box.append(Gtk.Image(icon_name="view-sort-descending-symbolic"))
        filter_btn_box.append(Gtk.Label(label="Filters"))
        self._filter_panel_button = Gtk.Button(
            child=filter_btn_box,
            tooltip_text="Filter events",
            css_classes=["pill"],
        )
        self._filter_panel_button.connect("clicked", self._show_filter_panel)
        controls_row.append(self._filter_panel_button)

        # Event list.
        scroll = Gtk.ScrolledWindow(
            vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            margin_start=8,
            margin_end=8,
            margin_bottom=8,
        )
        self._list_stack = Gtk.Stack(vexpand=True, hhomogeneous=False, vhomogeneous=False)
        event_sidebar.append(self._list_stack)
        self._list_stack.add_named(scroll, "events")
        self._timeline = TimelineModel()
        factory = Gtk.SignalListItemFactory()
        factory.connect("bind", self._bind_event_item)
        factory.connect("unbind", lambda _, item: item.set_child(None))
        self._event_list = Gtk.ListView(
            model=self._timeline.selection,
            factory=factory,
            single_click_activate=True,
            css_classes=["boxed-list", "halo-timeline-list"],
        )
        self._event_list.connect("activate", self._activate_index)
        scroll.set_child(self._event_list)
        self._list_placeholder = Adw.StatusPage(
            icon_name="document-open-recent-symbolic",
            title="No events",
            description="No recorded events found.",
        )
        self._list_stack.add_named(self._list_placeholder, "empty")
        self._list_stack.set_visible_child_name("empty")
        self._paging_actions = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        event_sidebar.append(self._paging_actions)

        filter_sidebar = self._build_filter_sidebar()
        self._sidebar_stack.add_named(filter_sidebar, "filters")
        self._sidebar_stack.set_visible_child_name("events")

        # --- Content navigation page ---
        content_page = Adw.NavigationPage(title="Event Playback")
        self._nav_split.set_content(content_page)

        content_toolbar = Adw.ToolbarView()

        self._content_header = Adw.HeaderBar(
            show_start_title_buttons=False,
            show_end_title_buttons=False,
        )
        self._content_header.set_title_widget(Adw.WindowTitle(title="Event Playback"))
        self._content_header.set_visible(self._nav_split.get_collapsed())
        self._nav_split.connect("notify::collapsed", self._sync_content_header)
        content_toolbar.add_top_bar(self._content_header)

        content_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            hexpand=True,
            valign=Gtk.Align.START,
            margin_start=12,
            margin_end=12,
            margin_top=8,
            margin_bottom=12,
            css_classes=["card", "halo-card"],
        )
        content_box.set_overflow(Gtk.Overflow.HIDDEN)
        detail_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        detail_scroll.set_child(content_box)
        content_toolbar.set_content(detail_scroll)
        content_page.set_child(content_toolbar)

        # Player widget.
        self._player = _VideoPlayer(
            on_previous=self._on_previous_event,
            on_next=self._on_next_event,
            on_finished=self._on_playback_finished,
            on_retry=self._retry_current_recording,
        )
        self._player.set_vexpand(False)
        content_box.append(self._player)

        self._details_row = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=2,
            row_spacing=8,
            column_spacing=12,
            margin_start=16,
            margin_end=16,
            margin_bottom=14,
            hexpand=True,
        )
        content_box.append(self._details_row)

        identity = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        self._details_row.append(identity)

        self._event_icon = Gtk.Image(pixel_size=24, valign=Gtk.Align.CENTER)
        self._event_icon.add_css_class("event-symbol")
        identity.append(self._event_icon)

        event_text = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        identity.append(event_text)

        self._event_type_label = Gtk.Label(
            xalign=0,
            css_classes=["halo-section-heading"],
            wrap=True,
        )
        event_text.append(self._event_type_label)

        self._event_detail_label = Gtk.Label(
            xalign=0,
            css_classes=["dim-label", "caption"],
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
        )
        event_text.append(self._event_detail_label)

        actions_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=2,
            row_spacing=4,
            column_spacing=4,
            halign=Gtk.Align.END,
            valign=Gtk.Align.CENTER,
        )
        self._details_row.append(actions_box)
        clip_actions = Gtk.Box(spacing=4)
        file_actions = Gtk.Box(spacing=4)
        for group in (clip_actions, file_actions):
            actions_box.append(group)
            group.get_parent().set_focusable(False)

        def _action_btn(icon, tip, cb):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat"])
            b.connect("clicked", cb)
            return b

        clip_actions.append(
            _action_btn("camera-photo-symbolic", "Save screenshot", self._on_screenshot)
        )
        self._favorite_btn = _action_btn("non-starred-symbolic", "Favorite", self._on_favorite)
        clip_actions.append(self._favorite_btn)
        self._share_btn = _action_btn("edit-copy-symbolic", "Copy Recording URL", self._on_share)
        clip_actions.append(self._share_btn)
        self._download_btn = _action_btn(
            "document-save-symbolic", "Download Recording", self._on_download
        )
        file_actions.append(self._download_btn)
        self._delete_local_btn = _action_btn(
            "edit-delete-symbolic", "Delete local copy…", self._on_delete
        )
        self._delete_local_btn.set_visible(False)
        file_actions.append(self._delete_local_btn)
        self._clear_event_details()

        from halo_gtk.alarm_history import AlarmHistoryView

        self._alarm_history = AlarmHistoryView(
            on_camera_history=self._show_camera_history,
            on_open_alarm=self._open_alarm_history_event,
        )
        self._mode_stack.add_named(self._alarm_history, "alarm")

    def _show_camera_history(self) -> None:
        self._alarm_history.deactivate(clear=True)
        self._alarm_history_active = False
        self._selected_device_index = 0
        self._update_device_filter_label()
        self._mode_stack.set_visible_child_name("camera")
        self.refresh()

    def show_alarm_history(self, location_id: str | None = None) -> None:
        """Open cloud Alarm rows without starting any camera history/media work."""
        _cancel_history_fetch(self)
        self._history_request_generation += 1
        self._history_loading = False
        self._alarm_history_active = True
        self._pending_event_id = self._selected_device_id = None
        self._selected_device_index = len(self._device_options) + 1
        self._reset_current_event()
        if callback := getattr(self, "_on_title_change", None):
            callback(None)
        self._mode_stack.set_visible_child_name("alarm")
        self._alarm_history.refresh(location_id)

    def _open_alarm_history_event(self, event) -> None:
        root = self.get_root()
        open_alarm = getattr(root, "open_alarm_location", None)
        if callable(open_alarm):
            open_alarm(
                event.location_id, asset_id=event.asset_id, zid=event.zid, event_id=event.event_id
            )

    def _sync_content_header(self, split_view: Adw.NavigationSplitView, _pspec) -> None:
        self._content_header.set_visible(split_view.get_collapsed())

    def _build_filter_sidebar(self) -> Gtk.Box:
        sidebar = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            margin_top=8,
            margin_start=12,
            margin_end=12,
            margin_bottom=12,
            hexpand=True,
            vexpand=True,
        )

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        back_btn = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back")
        back_btn.connect("clicked", self._hide_filter_panel)
        title_row.append(back_btn)
        title_row.append(
            Gtk.Label(
                label="Filter Events",
                xalign=0,
                hexpand=True,
                css_classes=["title-3"],
            )
        )
        sidebar.append(title_row)
        sidebar.append(Gtk.Separator())

        clear_btn = Gtk.Button(label="Clear filters", halign=Gtk.Align.END, css_classes=["flat"])
        clear_btn.connect("clicked", self._clear_filters)
        sidebar.append(clear_btn)

        apply_btn = Gtk.Button(label="Filter Events", css_classes=["suggested-action"])
        apply_btn.connect("clicked", self._apply_filters)
        sidebar.append(apply_btn)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        sidebar.append(scroll)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        scroll.set_child(content)

        content.append(self._build_filter_section("Event Type", _EVENT_FILTERS))
        content.append(self._build_filter_section("Event Tags", _TAG_FILTERS))
        return sidebar

    def _build_filter_section(
        self,
        title: str,
        filters: list[tuple[str, str]],
    ) -> Gtk.Box:
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        header.append(Gtk.Label(label=title, xalign=0, hexpand=True, css_classes=["heading"]))
        select_all = Gtk.Button(label="Select All", css_classes=["flat"])
        select_all.connect("clicked", self._select_all_filters, [item[0] for item in filters])
        header.append(select_all)
        section.append(header)

        for key, label in filters:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.set_margin_bottom(2)
            image = Gtk.Image(pixel_size=20)
            image.add_css_class("event-symbol")
            _set_activity_image(image, _filter_icon_event(key))
            row.append(image)

            check = Gtk.CheckButton(label=label, hexpand=True)
            check.set_active(key in self._staged_filter_keys)
            check.connect("toggled", self._on_filter_toggled, key)
            self._filter_buttons[key] = check
            row.append(check)
            section.append(row)

        return section

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def on_page_hidden(self) -> None:
        """Stop playback and reject delayed history work after page exit."""
        _dismiss_removal(self)
        self._selection = None
        self._save_ui_generation = getattr(self, "_save_ui_generation", 0) + 1
        _cancel_history_fetch(self)
        self._history_request_generation += 1
        self._playback_request_generation += 1
        self._history_loading = False
        self._pending_event_id = self._selected_device_id = None
        if view := getattr(self, "_alarm_history", None):
            view.deactivate(clear=True)
        self._player.deactivate()
        self._nav_split.set_show_content(False)

    def refresh(
        self,
        filter_device_id: int | None = None,
        select_event_id: int | None = None,
    ) -> None:
        """Load event history.  Optionally pre-select *filter_device_id*."""
        _dismiss_removal(self)
        self._selection = None
        self._save_ui_generation = getattr(self, "_save_ui_generation", 0) + 1
        client = get_client()
        self._history_client = client
        self._history_account_generation = getattr(client, "_published_generation", None)
        if client is None or not client.is_authenticated:
            self._show_signed_out_state()
            return

        if filter_device_id is not None and getattr(self, "_alarm_history_active", False):
            self._alarm_history.deactivate(clear=True)
            self._alarm_history_active = False
            self._mode_stack.set_visible_child_name("camera")
        if getattr(self, "_alarm_history_active", False):
            self._alarm_history.refresh()
            return

        self._reset_current_event()
        self._selected_device_id = filter_device_id
        self._pending_event_id = select_event_id
        self._events = []
        if filter_device_id is not None:
            # Retire the previous index (including the Alarm sentinel) before
            # constructing the very first request for this camera.
            self._selected_device_index = 0
            if select_event_id is not None:
                self._active_filter_keys.clear()
                self._staged_filter_keys.clear()
                self._sync_filter_buttons()
                self._hide_filter_panel()
        favorites.request_reconcile(self._after_favorite_change, force=True)

        self._nav_split.set_show_content(False)
        self._list_placeholder.set_title("Loading…")
        self._list_placeholder.set_description("")
        self._clear_event_list()
        self._reset_history_pagination()

        self._start_history_fetch(append=False)

    def _show_signed_out_state(self) -> None:
        if view := getattr(self, "_alarm_history", None):
            view.deactivate(clear=True)
            self._alarm_history_active = False
            self._mode_stack.set_visible_child_name("camera")
        _cancel_history_fetch(self)
        self._history_request_generation += 1
        self._playback_request_generation += 1
        self._history_loading = False
        self._devices = []
        self._device_options = []
        self._events = []
        self._selected_device_id = None
        self._pending_event_id = None
        _dismiss_removal(self)
        self._selection = None
        self._current_event = None
        self._player.stop()
        self._clear_event_details()
        self._nav_split.set_show_content(False)
        self._clear_event_list()
        self._selected_device_index = 0
        self._active_filter_keys.clear()
        self._staged_filter_keys.clear()
        self._rebuild_device_filter()
        self._sync_filter_buttons()

        self._list_placeholder.set_title("Not signed in")
        self._list_placeholder.set_description(
            "Sign in to your Ring account to view event history."
        )
        if self._on_title_change is not None:
            self._on_title_change(None)

    def show_event_by_id(self, device_id: int, event_id: int) -> None:
        """Load history for a device and play the requested event."""
        self.refresh(filter_device_id=device_id, select_event_id=event_id)

    # ------------------------------------------------------------------
    # Data fetching
    # ------------------------------------------------------------------

    def _start_history_fetch(self, *, append: bool, retry_failed: bool = False) -> None:
        client = self._history_client
        if client is None or client is not get_client():
            self.refresh()
            return
        if getattr(self, "_alarm_history_active", False):
            self._alarm_history.refresh()
            return
        if append:
            if self._history_loading or self._history_exhausted:
                return
            generation = self._history_request_generation
        else:
            self._history_request_generation += 1
            generation = self._history_request_generation

        device_ids = self._selected_history_device_ids()
        if append:
            candidates = (
                self._history_failed_device_ids
                if retry_failed
                else self._history_older_than_by_device.keys()
            )
            device_ids = set(candidates) if device_ids is None else device_ids & candidates
            device_ids -= self._history_exhausted_device_ids
            if not retry_failed:
                device_ids -= self._history_failed_device_ids
            if not device_ids:
                return

        _cancel_history_fetch(self)
        self._history_cancel = threading.Event()
        self._history_loading = True
        backend_kind = self._backend_history_kind()
        older_than = dict(self._history_older_than_by_device) if append else None
        threading.Thread(
            target=self._fetch_history,
            kwargs={
                "client": client,
                "append": append,
                "generation": generation,
                "device_ids": device_ids,
                "backend_kind": backend_kind,
                "cancel_event": self._history_cancel,
                "older_than": older_than,
            },
            daemon=True,
        ).start()

    def _fetch_history(
        self,
        *,
        client,
        append: bool,
        generation: int,
        device_ids: set[int] | None,
        backend_kind: str | None,
        older_than: dict[int, int] | None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if client is None or client is not get_client() or (cancel_event and cancel_event.is_set()):
            return
        try:
            page = client.event_history_page(
                limit=_HISTORY_PAGE_LIMIT,
                kind=backend_kind,
                older_than=older_than,
                device_ids=device_ids,
                cancel_event=cancel_event,
            )
            if cancel_event is None or not cancel_event.is_set():
                GLib.idle_add(self._populate_events, page, append, generation, client)
        except Exception as exc:
            if cancel_event is None or not cancel_event.is_set():
                _log.debug("Camera history unavailable (%s)", type(exc).__name__)
                GLib.idle_add(
                    self._show_fetch_error, "Check your connection and retry.", generation, client
                )

    def _populate_events(self, page, append: bool, generation: int, client) -> bool:
        if (
            client is not get_client()
            or generation != self._history_request_generation
            or getattr(self, "_alarm_history_active", False)
        ):
            return GLib.SOURCE_REMOVE
        devices, events = page.devices, page.events
        self._history_loading = False
        if not append:
            self._events = []
            self._history_seen_keys.clear()
            self._history_older_than_by_device.clear()
            self._history_exhausted_device_ids.clear()
            self._history_failed_device_ids.clear()
            self._history_exhausted = False

        new_events = []
        for event in events:
            device = event.get("_device")
            device_id = int(device.id) if device is not None else None
            event_id = event.get("id")
            if event_id is None:
                continue
            key = (device_id, int(event_id))
            if key in self._history_seen_keys:
                continue
            self._history_seen_keys.add(key)
            new_events.append(event)
        self._history_older_than_by_device.update(page.cursors)
        self._history_exhausted_device_ids.update(page.exhausted)
        self._history_failed_device_ids.difference_update(page.cursors, page.exhausted)
        self._history_failed_device_ids.update(page.failed)
        self._history_exhausted = not self._history_failed_device_ids and not (
            self._history_older_than_by_device.keys() - self._history_exhausted_device_ids
        )

        self._events.extend(new_events)
        self._events.sort(key=_event_sort_key, reverse=True)
        self._devices = _devices_with_history_events(devices, self._events)
        if not append:
            requested = self._selected_history_device_ids()
            self._device_options = _history_filter_devices(devices)
            self._selected_device_index = next(
                (
                    i
                    for i, device in enumerate(self._device_options, 1)
                    if requested and device.id in requested
                ),
                0,
            )
            self._selected_device_id = None
            self._rebuild_device_filter()
            if requested and not self._selected_device_index:
                self._pending_event_id = None
                self._events.clear()
                self._list_placeholder.set_title("Camera unavailable")
                self._list_placeholder.set_description("Choose another camera or refresh Devices.")
                return GLib.SOURCE_REMOVE

        self._fill_event_rows()
        if self._pending_event_id is not None:
            self._pending_event_id = None
            if self._history_failed_device_ids:
                self._show_save_toast("Camera history unavailable. Retry to check this event.")
            elif self._history_exhausted:
                self._show_save_toast("This event is no longer available in camera history.")
            else:
                self._show_save_toast("Event not on this page. Load older events to look further.")
        return GLib.SOURCE_REMOVE

    def _fill_event_rows(self) -> None:
        if getattr(self, "_alarm_history_active", False):
            return
        visible_events = self._visible_events()
        self._timeline.update(visible_events)
        self._list_stack.set_visible_child_name("events" if visible_events else "empty")
        self._paging_actions.remove_all()
        if not visible_events:
            if self._history_failed_device_ids:
                self._list_placeholder.set_title("Some camera history is unavailable")
                self._list_placeholder.set_description("Retry to load events from those cameras.")
            elif self._active_filter_keys:
                self._list_placeholder.set_title("No matching events")
                self._list_placeholder.set_description("No events match the current filters.")
            else:
                self._list_placeholder.set_title("No events")
                self._list_placeholder.set_description("No recorded events found.")
            self._player.stop()
            self._current_event = None
            self._clear_event_details()
            self._update_favorite_button()
            if (
                not self._history_exhausted
                and self._selected_device_index != len(self._device_options) + 1
            ):
                self._paging_actions.append(self._make_load_older_row(empty=True))
            return

        pending_row = None
        current_row = None
        current_id = (
            favorites.favorite_id_for_event(self._current_event)
            if self._current_event is not None
            else None
        )
        for row, ev in enumerate(visible_events):
            if ev is self._current_event or (
                current_id is not None and favorites.favorite_id_for_event(ev) == current_id
            ):
                current_row = row
            if self._pending_event_id is not None and _matches_history_target(
                ev,
                next(iter(self._selected_history_device_ids() or ()), None),
                self._pending_event_id,
            ):
                pending_row = row

        if not self._history_exhausted:
            self._paging_actions.append(self._make_load_older_row())

        if pending_row is not None:
            self._pending_event_id = None
            self._activate_index(self._event_list, pending_row)
        elif current_row is not None:
            # Rebuilding rows must retain navigation for the clip already playing.
            # Selecting the replacement row does not reactivate or reload it.
            self._timeline.select(current_row)

    def _activate_index(self, view, index):
        if (item := self._timeline.select(index)) is not None:
            self._on_event_selected(view, item)

    def _bind_event_item(self, _factory, item):
        position = item.get_position()
        before = self._timeline.store.get_item(position - 1) if position else None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, can_target=False)
        header = self._event_date_header(item.get_item(), before)
        if header is not None:
            box.append(header)
        box.append(self._make_event_row(item.get_item()._event_data))
        item.set_child(box)

    def _make_event_row(self, event: dict) -> Gtk.Box:
        device = event.get("_device")
        created_at = event.get("created_at")
        metadata_missing = bool(event.get("_metadata_missing"))

        if metadata_missing:
            title = "Missing Metadata"
            subtitle = event.get("_missing_metadata_filename") or "Unknown local clip"
        else:
            subtitle = (
                device_names.display_name(device)
                if device is not None
                else device_names.display_name_for_id(
                    event.get("device_id"),
                    event.get("camera_name", "Unknown camera"),
                )
            )
            title = activity_icons.activity_label(event)

        row = Gtk.Box(spacing=10, margin_start=10, margin_end=10, margin_top=8, margin_bottom=8)
        row.set_tooltip_text(_event_datetime_label(created_at) or "Event time unavailable")
        icon = Gtk.Image(pixel_size=20, css_classes=["event-symbol", "halo-event-icon"])
        _set_activity_image(icon, event)
        row.append(icon)
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        labels.append(Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END))
        labels.append(
            Gtk.Label(
                label=subtitle,
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
                css_classes=["dim-label", "caption"],
            )
        )
        row.append(labels)
        if created_at is not None:
            _, time_text = _event_list_time_parts(created_at)
            row.append(Gtk.Label(label=time_text, xalign=1, css_classes=["dim-label", "caption"]))
        row.append(Gtk.Image(icon_name="go-next-symbolic"))
        return row

    @staticmethod
    def _event_date_header(row, before):
        """Group adjacent timeline rows without introducing selectable fake events."""
        event = getattr(row, "_event_data", None)
        if event is None:
            return None
        current = _normalized_event_datetime(event.get("created_at"))
        previous_event = getattr(before, "_event_data", None)
        previous = (
            _normalized_event_datetime(previous_event.get("created_at"))
            if previous_event is not None
            else None
        )
        current_date = current.astimezone().date() if current else None
        previous_date = previous.astimezone().date() if previous else None
        if previous_event is not None and current_date == previous_date:
            return None
        date_text, _time_text = _event_list_time_parts(event.get("created_at"))
        return Gtk.Label(
            label=date_text or "Date unavailable",
            xalign=0,
            margin_top=14,
            margin_bottom=8,
            margin_start=12,
            margin_end=12,
            css_classes=["halo-section-heading", "halo-timeline-date"],
        )

    def _make_load_older_row(self, *, empty: bool = False) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        actions = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            margin_top=10,
            margin_bottom=10,
        )
        if self._history_failed_device_ids:
            message = "Some cameras did not respond."
        elif self._active_filter_keys and empty:
            message = "No matches on these pages. Try older events."
        else:
            message = None
        if message:
            actions.append(Gtk.Label(label=message, wrap=True, justify=Gtk.Justification.CENTER))
        available = (
            self._history_older_than_by_device.keys()
            - self._history_exhausted_device_ids
            - self._history_failed_device_ids
        )
        if available:
            button = Gtk.Button(label="Load Older Events")
            button.connect("clicked", self._on_load_older_clicked)
            actions.append(button)
        if self._history_failed_device_ids:
            retry = Gtk.Button(
                label="Retry Cameras", tooltip_text="Retry unavailable camera history"
            )
            retry.connect(
                "clicked", lambda *_: self._start_history_fetch(append=True, retry_failed=True)
            )
            actions.append(retry)
        actions.set_sensitive(not self._history_loading)
        row.set_child(actions)
        return row

    def _show_fetch_error(self, message: str, generation: int | None = None, client=None) -> bool:
        if (client is not None and client is not get_client()) or (
            generation is not None and generation != self._history_request_generation
        ):
            return GLib.SOURCE_REMOVE
        self._history_loading = False
        self._pending_event_id = None
        self._list_placeholder.set_title("Failed to load events")
        self._list_placeholder.set_description(message)
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # Event selection → playback
    # ------------------------------------------------------------------

    def _on_event_selected(self, list_box: Gtk.ListView, row) -> None:
        if getattr(self, "_alarm_history_active", False):
            return
        if row is None:
            return
        event = getattr(row, "_event_data", None)
        if event is None:
            return
        selection = RecordingSelection(
            self._history_client,
            self._history_account_generation,
            event.get("_device"),
            event.get("id"),
            event.get("_local_video_path"),
        )
        if not selection.current():
            self._show_save_toast("Camera or account changed. Refresh Activity.")
            return
        _dismiss_removal(self)
        self._player.stop()
        self._selection = selection
        self._current_event = event
        self._update_favorite_button()
        self._update_event_details(event)
        self._nav_split.set_show_content(True)

        if self._on_title_change is not None:
            device = event.get("_device")
            camera_name = (
                device_names.display_name(device)
                if device is not None
                else device_names.display_name_for_id(
                    event.get("device_id"),
                    event.get("camera_name", "Unknown camera"),
                )
            )
            self._on_title_change(camera_name)

        self._retry_current_recording()

    def _selected_recording(self) -> RecordingSelection | None:
        selection = self._selection
        if selection and self._current_event is not None and selection.matches(self._current_event):
            return selection
        self._show_save_toast("Camera or account changed. Refresh Activity.")
        return None

    def _retry_current_recording(self) -> None:
        if self._current_event is None or (selection := self._selected_recording()) is None:
            return
        self._playback_request_generation += 1
        threading.Thread(
            target=self._load_and_play,
            args=(selection, self._playback_request_generation, self._save_ui_generation),
            daemon=True,
        ).start()

    def _load_and_play(
        self, selection: RecordingSelection, generation: int, ui_generation: int
    ) -> None:
        if not selection.current() or generation != self._playback_request_generation:
            return

        def deliver(method, *args):
            self._queue_history_result(
                selection, ui_generation, method, *args, playback_generation=generation
            )

        if selection.local_path:
            deliver("_load_file_if_current", Path(selection.local_path), generation)
            return
        try:
            url = selection.url()
            if url:
                deliver("_load_url_if_current", url, generation)
            else:
                deliver("_show_recording_error", "No recording is available")
        except Exception as exc:
            _log.debug("Could not load recording (%s)", type(exc).__name__)
            deliver("_show_recording_error", "Could not load the recording. Try again.")

    def _show_recording_error(self, message: str) -> None:
        self._player.show_error(message)

    def _queue_history_result(
        self, selection, generation, method, *args, playback_generation=None
    ) -> None:
        """Deliver an operation result only to its still-visible page and session."""
        reference = weakref.ref(self)

        def deliver():
            page = reference()
            if (
                page is None
                or selection is not page._selection
                or not selection.current()
                or page.get_root() is None
                or getattr(page, "_save_ui_generation", 0) != generation
                or (
                    playback_generation is not None
                    and page._playback_request_generation != playback_generation
                )
            ):
                return GLib.SOURCE_REMOVE
            root = page.get_root()
            app = root.get_application() if hasattr(root, "get_application") else None
            if app is None or not hasattr(app, "is_quitting") or not app.is_quitting():
                getattr(page, method)(*args)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(deliver)

    def _load_file_if_current(self, path: Path, generation: int) -> bool:
        if generation == self._playback_request_generation:
            self._player.load_file(path)
        return GLib.SOURCE_REMOVE

    def _load_url_if_current(self, url: str, generation: int) -> bool:
        if generation == self._playback_request_generation:
            self._player.load_url(url)
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # Action callbacks
    # ------------------------------------------------------------------

    def _on_favorite(self, *_) -> None:
        ev = self._current_event
        if ev is None or not self._selected_recording() or not favorites.archive_available():
            return
        if ev.get("_metadata_missing"):
            _log.debug("Cannot remove local favorite with missing metadata from Favorite button")
            return
        if ev.get("_is_local_favorite") or favorites.cached_is_favorited(ev):
            self._confirm_remove_local_favorite(ev)
            return

        thumbnail = self._player.get_current_frame_png()
        self._start_media_save(ev, "favorite", thumbnail=thumbnail)

    def _start_media_save(self, event: dict, kind: str, *, thumbnail=None) -> None:
        selection = self._selected_recording()
        if selection is None or self._current_event is not event:
            return
        client, device, event_id = selection.client, selection.device, selection.event_id
        event = dict(event)
        if device is None or event_id is None:
            self._show_save_toast("No recording is available to save")
            return

        async def operation(job):
            job.checkpoint()
            url = await asyncio.wrap_future(
                client.submit(client.async_recording_url(device, event_id, selection.generation))
            )
            job.checkpoint()
            if not url:
                raise DownloadError("No recording is available")
            if kind == "favorite":
                return await favorites.async_add_favorite(
                    event, url, thumbnail_bytes=thumbnail, control=job
                )
            dest = media_paths.video_dir(device_names.display_name(device))
            event_kind = re.sub(r"[^A-Za-z0-9._-]+", "-", str(event.get("kind") or "event"))
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            name = f"{stamp}_{event_kind.strip('-.') or 'event'}.mp4"
            path = await async_download_https(url, dest / name, replace_existing=False, control=job)
            return {"path": path, "open_after": media_paths.should_open_after_save()}

        def finished(page, result):
            if kind == "favorite":
                favorites.request_reconcile(page._after_favorite_change, force=True)
            elif result["open_after"]:
                page._open_folder(result["path"].parent)

        self._submit_save_job(
            client,
            (kind, favorites.favorite_id_for_event(event)),
            "Saving favorite" if kind == "favorite" else "Saving recording",
            operation,
            on_success=finished,
            is_current=selection.current,
        )

    def _show_save_toast(self, message: str, **kwargs):
        root = self.get_root()
        if root is not None and hasattr(root, "show_toast"):
            return root.show_toast(message, **kwargs)
        return None

    def _submit_save_job(self, owner, key, label, operation, *, on_success=None, is_current=None):
        page_ref = weakref.ref(self)
        root = self.get_root()
        root_ref = weakref.ref(root) if root is not None else lambda: None
        generation = getattr(self, "_save_ui_generation", 0)
        toasts = getattr(self, "_save_job_toasts", None)
        if toasts is None:
            toasts = self._save_job_toasts = {}

        def update(job):
            window = root_ref()
            if window is None or not hasattr(window, "show_toast"):
                return
            app = window.get_application() if hasattr(window, "get_application") else None
            if app is not None and hasattr(app, "is_quitting") and app.is_quitting():
                return
            toast = toasts.get(id(job))
            if job.state in {"queued", "running", "committing"}:
                title = job.label
                if job.state == "queued":
                    title += " — queued"
                elif job.state == "committing":
                    title = "Finishing save…"
                elif job.total:
                    title += f" — {min(100, job.downloaded * 100 // job.total)}%"
                elif job.downloaded:
                    title += f" — {job.downloaded / (1024 * 1024):.1f} MB"
                if toast is None:

                    def cancel():
                        cancelled = job.cancel()
                        if active := toasts.get(id(job)):
                            active.set_title("Cancelling save…" if cancelled else "Finishing save…")
                            active.set_button_label(None)

                    toast = window.show_toast(title, button_label="Cancel", callback=cancel)
                    if toast is not None:
                        toast.set_timeout(0)
                        toasts[id(job)] = toast
                elif toast is not None:
                    toast.set_title(title)
                if toast is not None and job.state == "committing":
                    toast.set_button_label(None)
                return
            if toast is not None:
                toast.dismiss()
                toasts.pop(id(job), None)
            if is_current is not None and not is_current():
                return
            if job.state == "succeeded":
                page = page_ref()
                if (
                    on_success is not None
                    and page is not None
                    and page.get_root() is window
                    and getattr(page, "_save_ui_generation", 0) == generation
                ):
                    on_success(page, job.result)
                window.show_toast(
                    "Local copy deleted" if job.key[0] == "remove-favorite" else "Saved"
                )
            elif job.state == "cancelled":
                window.show_toast("Save cancelled")
            else:
                message = (
                    "Saving timed out. Try again."
                    if isinstance(job.error, TimeoutError)
                    else "Could not save. Try again."
                )
                if job.key[0] == "remove-favorite":
                    message = "Could not confirm deletion. Check Favorites."
                window.show_toast(message)
                _log.debug("Save failed (%s)", type(job.error).__name__)

        try:
            return save_jobs.get_manager().submit(
                owner, key, label, operation, on_update=update, is_current=is_current
            )
        except save_jobs.SaveQueueFull:
            self._show_save_toast("The save queue is full. Try again when another save finishes.")
            return None

    def _remove_local_favorite(self, event, selection) -> None:
        async def operation(job):
            if not await favorites.async_remove_favorite(event, control=job):
                raise OSError("The saved copy is no longer available")

        def finished(page, _result):
            page._after_local_removal(event)

        key = favorites.favorite_id_for_event(event) or event["_local_video_path"]
        self._submit_save_job(
            selection.client,
            ("remove-favorite", key),
            "Deleting local copy",
            operation,
            on_success=finished,
            is_current=selection.current,
        )

    def _after_local_removal(self, event):
        current = self._current_event
        if current and current.get("_local_video_path") == event["_local_video_path"]:
            self._reset_current_event()
        favorites.request_reconcile(self._after_favorite_change, force=True)

    def _after_favorite_change(self) -> bool:
        if self._history_client is not get_client() or getattr(self, "_history_loading", False):
            return GLib.SOURCE_REMOVE
        if favorites.archive_read_failed():
            self._show_save_toast("Could not read Favorites. Check the archive in Settings.")
        self._update_favorite_button()
        self._fill_event_rows()
        return GLib.SOURCE_REMOVE

    def _on_share(self, *_) -> None:
        """Copy the local filesystem path or a Ring recording URL."""
        if (selection := self._selected_recording()) is None:
            return
        if selection.local_path:
            self._do_copy_clipboard(str(selection.local_path), local=True)
            return
        threading.Thread(
            target=self._copy_url_to_clipboard,
            args=(selection, self._save_ui_generation, self._playback_request_generation),
            daemon=True,
        ).start()

    def _copy_url_to_clipboard(self, selection, generation, playback) -> None:
        if generation != self._save_ui_generation or playback != self._playback_request_generation:
            return
        try:
            url = selection.url()
            message = "No recording URL is available"
        except Exception as exc:
            _log.debug("Could not get recording URL (%s)", type(exc).__name__)
            url = None
            message = "Could not get the recording URL. Try again."
        self._queue_history_result(
            selection,
            generation,
            "_do_copy_clipboard" if url else "_show_save_toast",
            url or message,
            playback_generation=playback,
        )

    def _do_copy_clipboard(self, text: str, *, local: bool = False) -> bool:
        display = self.get_display()
        if display is not None:
            clipboard = display.get_clipboard()
            clipboard.set(text)
            self._show_save_toast("Local path copied" if local else "Recording URL copied")
        return GLib.SOURCE_REMOVE

    def _on_download(self, *_) -> None:
        ev = self._current_event
        if ev is None or not self._selected_recording():
            return
        if local_path := ev.get("_local_video_path"):
            self._open_folder(Path(local_path).parent)
            return
        self._start_media_save(ev, "download")

    def _on_screenshot(self, *_) -> None:
        if getattr(self, "_alarm_history_active", False):
            return
        if (selection := self._selected_recording()) is None:
            return
        png = self._player.get_current_frame_png()
        if png is None:
            self._show_save_toast("No video frame is available to save")
            return
        device = self._current_event.get("_device") if self._current_event is not None else None
        camera_name = device_names.display_name(device) if device is not None else None

        async def operation(job):
            dest = media_paths.snapshot_dir(camera_name)
            job.begin_commit()
            path = media_paths.write_unique_bytes(
                dest, datetime.now().strftime("%Y-%m-%d_%H-%M-%S"), ".png", png
            )
            return {"path": path, "open_after": media_paths.should_open_after_save()}

        def finished(page, result):
            if result["open_after"]:
                page._open_folder(result["path"].parent)

        self._submit_save_job(
            selection.client,
            ("screenshot", id(self._current_event)),
            "Saving screenshot",
            operation,
            on_success=finished,
            is_current=selection.current,
        )

    def _open_folder(self, path: Path) -> bool:
        try:
            media_paths.open_folder(path)
        except Exception as exc:
            _log.debug("Failed to open media folder: %s", exc)
        return GLib.SOURCE_REMOVE

    def _on_delete(self, *_) -> None:
        event = self._current_event
        if event and event.get("_is_local_favorite"):
            self._confirm_remove_local_favorite(event)

    def _confirm_remove_local_favorite(self, event: dict) -> None:
        selection = self._selected_recording()
        if (
            selection is None
            or event is not self._current_event
            or not favorites.archive_available()
        ):
            return
        if not event.get("_is_local_favorite"):
            key = favorites.favorite_id_for_event(event)
            event = next(
                (
                    item
                    for item in favorites.cached_favorite_events()
                    if key is not None and item.get("_favorite_id") == key
                ),
                None,
            )
        if not event or not event.get("_local_video_path"):
            self._show_save_toast("Saved copy unavailable. Refresh Activity.")
            return
        _dismiss_removal(self)
        dialog = Adw.AlertDialog(
            heading="Delete this local recording?",
            body=(
                "Removing this Favorite permanently deletes the archived video from this computer. "
                "It may be your only copy. Saving a copy keeps the Favorite and exports the video "
                "to your recording folder. Ring recordings are unchanged."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("copy", "Save a Copy")
        dialog.add_response("remove", "Delete Local Copy")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        self._removal_dialog = dialog
        dialog.connect("response", self._on_remove_local_favorite_confirmed, dict(event), selection)
        dialog.present(self)

    def _on_remove_local_favorite_confirmed(self, dialog, response, event, selection) -> None:
        if self._removal_dialog is not dialog:
            return
        self._removal_dialog = None
        if (
            response == "cancel"
            or self._selection is not selection
            or self._selected_recording() is not selection
            or not favorites.archive_available()
        ):
            return
        if response == "remove":
            self._remove_local_favorite(event, selection)
        elif response == "copy":
            source = Path(event["_local_video_path"])

            async def operation(job):
                archive = favorites.archive_directory()
                if archive is None or source.parent != archive / "videos" or source.is_symlink():
                    raise OSError("The archived copy is unavailable")
                destination = media_paths.video_dir(event.get("camera_name"))
                return await asyncio.to_thread(media_paths.copy_video, source, destination, job)

            self._submit_save_job(
                selection.client,
                ("copy-favorite", str(source)),
                "Saving a copy",
                operation,
                on_success=lambda page, path: page._open_folder(path.parent),
                is_current=selection.current,
            )

    def _on_previous_event(self) -> None:
        self._select_adjacent_event(-1)

    def _on_next_event(self) -> None:
        self._select_adjacent_event(1)

    def _on_playback_finished(self) -> None:
        if not _cfg.load().get("event_history_next_auto_play", False):
            return
        self._select_adjacent_event(1)

    def _select_adjacent_event(self, offset: int) -> None:
        selected = self._timeline.selection.get_selected()
        if selected != Gtk.INVALID_LIST_POSITION:
            self._activate_index(self._event_list, selected + offset)

    # ------------------------------------------------------------------
    # Sidebar filters
    # ------------------------------------------------------------------

    def _rebuild_device_filter(self) -> None:
        self._clear_device_filter_rows()
        self._device_filter_list.append(self._make_device_filter_row("All Cameras", 0))
        for index, device in enumerate(self._device_options, start=1):
            self._device_filter_list.append(
                self._make_device_filter_row(device_names.display_name(device), index)
            )
        self._device_filter_list.append(
            self._make_device_filter_row("Alarm, Sensors, and More", len(self._device_options) + 1)
        )
        self._update_device_filter_label()

    def _make_device_filter_row(self, label: str, index: int) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True)
        row._device_filter_index = index  # type: ignore[attr-defined]
        box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=10,
            margin_end=10,
        )
        box.append(Gtk.Image(icon_name="camera-video-symbolic"))
        box.append(
            Gtk.Label(
                label=label,
                xalign=0,
                hexpand=True,
                ellipsize=Pango.EllipsizeMode.END,
            )
        )
        check = Gtk.Image(icon_name="object-select-symbolic")
        check.set_visible(index == self._selected_device_index)
        box.append(check)
        row.set_child(box)
        row.connect("activate", self._on_device_filter_row_activate)
        return row

    def _on_device_filter_row_activated(self, _list_box, row: Gtk.ListBoxRow) -> None:
        self._activate_device_filter_index(getattr(row, "_device_filter_index", 0))

    def _on_device_filter_row_activate(self, row: Gtk.ListBoxRow) -> None:
        self._activate_device_filter_index(getattr(row, "_device_filter_index", 0))

    def _activate_device_filter_index(self, index: int) -> None:
        if index == self._selected_device_index:
            self._device_filter_popover.popdown()
            return
        self._pending_event_id = self._selected_device_id = None
        self._selected_device_index = index
        self._device_filter_popover.popdown()
        self._update_device_filter_label()
        self._rebuild_device_filter()
        self._reset_current_event()
        if self._selected_device_index == len(self._device_options) + 1:
            self.show_alarm_history()
            return
        self._alarm_history_active = False
        self._alarm_history.deactivate(clear=True)
        self._mode_stack.set_visible_child_name("camera")
        self._reload_history()

    def _update_device_filter_label(self) -> None:
        if self._selected_device_index == 0:
            label = "All Cameras"
        elif self._selected_device_index == len(self._device_options) + 1:
            label = "Alarm, Sensors, and More"
        elif 0 <= self._selected_device_index - 1 < len(self._device_options):
            label = device_names.display_name(self._device_options[self._selected_device_index - 1])
        else:
            self._selected_device_index = 0
            label = "All Cameras"
        self._device_filter_label.set_label(label)

    def _clear_device_filter_rows(self) -> None:
        while (row := self._device_filter_list.get_first_child()) is not None:
            self._device_filter_list.remove(row)

    def _show_filter_panel(self, *_):
        self._staged_filter_keys = set(self._active_filter_keys)
        self._sync_filter_buttons()
        self._sidebar_page.set_title("Filter Events")
        self._sidebar_stack.set_visible_child_name("filters")

    def _hide_filter_panel(self, *_):
        self._staged_filter_keys = set(self._active_filter_keys)
        self._sync_filter_buttons()
        self._sidebar_page.set_title("Event History")
        self._sidebar_stack.set_visible_child_name("events")

    def _apply_filters(self, *_):
        self._active_filter_keys = set(self._staged_filter_keys)
        self._reset_current_event()
        self._reload_history()
        self._hide_filter_panel()

    def _clear_filters(self, *_):
        self._staged_filter_keys.clear()
        self._active_filter_keys.clear()
        self._sync_filter_buttons()
        self._reset_current_event()
        self._reload_history()

    def _select_all_filters(self, _button, keys: list[str]) -> None:
        self._staged_filter_keys.update(keys)
        self._sync_filter_buttons()

    def _on_filter_toggled(self, button: Gtk.CheckButton, key: str) -> None:
        if button.get_active():
            self._staged_filter_keys.add(key)
        else:
            self._staged_filter_keys.discard(key)

    def _sync_filter_buttons(self) -> None:
        for key, button in self._filter_buttons.items():
            button.set_active(key in self._staged_filter_keys)

    def _reset_current_event(self) -> None:
        self._playback_request_generation += 1
        _dismiss_removal(self)
        self._selection = None
        self._current_event = None
        self._player.stop()
        self._clear_event_details()
        self._update_favorite_button()

    def _reload_history(self) -> None:
        self._list_placeholder.set_title("Loading…")
        self._list_placeholder.set_description("")
        self._clear_event_list()
        self._reset_history_pagination()
        self._start_history_fetch(append=False)

    def _reset_history_pagination(self) -> None:
        self._history_seen_keys.clear()
        self._history_older_than_by_device.clear()
        self._history_exhausted_device_ids.clear()
        self._history_failed_device_ids.clear()
        self._history_exhausted = False

    def _on_load_older_clicked(self, *_args) -> None:
        self._start_history_fetch(append=True)

    def _backend_history_kind(self) -> str | None:
        # A tag such as Favorite can match recordings of any kind.
        kinds = {_BACKEND_KIND_FILTERS.get(key) for key in self._active_filter_keys}
        if len(kinds) == 1:
            return next(iter(kinds))
        return None

    def _selected_history_device_ids(self) -> set[int] | None:
        if self._selected_device_id is not None:
            return {int(self._selected_device_id)}
        if self._selected_device_index > 0 and self._selected_device_index - 1 < len(
            self._device_options
        ):
            return {int(self._device_options[self._selected_device_index - 1].id)}
        return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _clear_event_list(self) -> None:
        self._timeline.update([])
        self._paging_actions.remove_all()
        self._list_stack.set_visible_child_name("empty")

    def _visible_events(self) -> list:
        if self._selected_device_index == len(self._device_options) + 1:
            return []

        filter_device = None
        if self._selected_device_index > 0 and self._selected_device_index - 1 < len(
            self._device_options
        ):
            filter_device = self._device_options[self._selected_device_index - 1]

        events = [
            e
            for e in self._events
            if filter_device is None or _event_matches_device(e, filter_device)
        ]
        if "favorite" in self._active_filter_keys:
            favorite_events = favorites.cached_favorite_events()
            if filter_device is not None:
                favorite_events = [
                    event
                    for event in favorite_events
                    if _event_matches_device(event, filter_device)
                ]
            events = _merge_favorite_events(events, favorite_events)
        if not self._active_filter_keys:
            return events
        return [event for event in events if self._event_matches_active_filters(event)]

    def _event_matches_active_filters(self, event: dict) -> bool:
        return any(self._event_matches_filter(event, key) for key in self._active_filter_keys)

    def _event_matches_filter(self, event: dict, key: str) -> bool:
        activity_key = activity_icons.activity_key(event)
        if key == "favorite":
            return bool(event.get("_is_local_favorite")) or favorites.cached_is_favorited(event)
        if key == "motion":
            return normalized_event_kind(event) == "motion" and activity_key == "motion"
        return activity_key == key

    def _update_event_details(self, event: dict) -> None:
        self._details_row.set_sensitive(True)
        _set_activity_image(self._event_icon, event)
        self._event_type_label.set_label(activity_icons.activity_label(event))
        local = bool(event.get("_local_video_path"))
        copy_name = "Copy Local Path" if local else "Copy Recording URL"
        download_name = "Show in Folder" if local else "Download Recording"
        self._download_btn.set_icon_name(
            "folder-open-symbolic" if local else "document-save-symbolic"
        )
        for button, name in ((self._download_btn, download_name), (self._share_btn, copy_name)):
            button.set_tooltip_text(name)
            button.update_property([Gtk.AccessibleProperty.LABEL], [name])

        if event.get("_metadata_missing"):
            detail = event.get("_missing_metadata_filename") or "Unknown local clip"
        else:
            device = event.get("_device")
            camera_name = (
                device_names.display_name(device)
                if device is not None
                else device_names.display_name_for_id(
                    event.get("device_id"),
                    event.get("camera_name", "Unknown camera"),
                )
            )
            when = _event_datetime_label(event.get("created_at"))
            detail = f"{camera_name} • {when}" if camera_name and when else camera_name or when
        self._event_detail_label.set_label(detail)

    def _clear_event_details(self) -> None:
        self._details_row.set_sensitive(False)
        _set_activity_image(self._event_icon, None)
        self._event_type_label.set_label("No Event Selected")
        self._event_detail_label.set_label("Select an event to begin playback")

    def _update_favorite_button(self) -> None:
        event = self._current_event
        self._delete_local_btn.set_visible(bool(event and event.get("_is_local_favorite")))
        if event is None or event.get("_metadata_missing") or not favorites.archive_available():
            self._favorite_btn.set_sensitive(False)
            self._favorite_btn.set_icon_name("non-starred-symbolic")
            self._favorite_btn.set_tooltip_text(
                "Sign in again with your keyring available to use Favorites"
                if event and not favorites.archive_available()
                else "Favorite"
            )
            return

        self._favorite_btn.set_sensitive(True)
        if event.get("_is_local_favorite") or favorites.cached_is_favorited(event):
            self._favorite_btn.set_icon_name("starred-symbolic")
            self._favorite_btn.set_tooltip_text("Remove local copy from Favorites…")
        else:
            self._favorite_btn.set_icon_name("non-starred-symbolic")
            self._favorite_btn.set_tooltip_text("Add to Favorites")
