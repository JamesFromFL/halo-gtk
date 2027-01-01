"""GStreamer playback, transport controls and zoom for a single recording."""

from __future__ import annotations

import logging
from contextlib import suppress
from pathlib import Path

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gst, Gtk, Pango  # noqa: E402

from halo_gtk.http_download import DownloadError, _validated_https_url  # noqa: E402
from halo_gtk.volume import VolumeMemory  # noqa: E402
from halo_gtk.zoom_view import ZOOM_MAX, ZOOM_MIN, ZOOM_STEP, ZoomPaintableView  # noqa: E402

_log = logging.getLogger(__name__)
_SEEK_DELAY_MS = 90


class RecordingPlayer(Gtk.Box):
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
        self._seek_id: int | None = None
        self._ended = False
        self._buffering = self._wants_playback = False
        self._muted = False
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
            # Never let playbin autoselect a separate video output.
            self._player = None
            return

        video_sink.set_property("sync", True)
        self._paintable = video_sink.get_property("paintable")
        self._player.set_property("video-sink", video_sink)

        self._bus = self._player.get_bus()
        self._attach_bus_watch()

    def _attach_bus_watch(self) -> None:
        if self._bus is None or self._bus_handlers:
            return
        self._bus.add_signal_watch()
        self._bus_handlers.extend(
            [
                self._bus.connect("message::eos", self._on_eos),
                self._bus.connect("message::error", self._on_bus_error),
                self._bus.connect("message::buffering", self._on_buffering),
                self._bus.connect("message::duration-changed", self._on_duration_changed),
                self._bus.connect("message::async-done", self._on_async_done),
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
            video_widget = Gtk.Box()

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
        self._overlay, self._message_box = overlay, message_box

        # Playback progress.
        progress_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=6,
            margin_start=12,
            margin_end=12,
        )
        self._transport = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.append(self._transport)
        self._transport.append(progress_row)

        self._scrubber = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.001)
        self._scrubber.set_draw_value(False)
        self._scrubber.set_hexpand(True)
        self._scrubber.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Playback position"],
        )
        # GtkScale owns the pointer sequence. A second click gesture can lose
        # its release signal when the scale claims a click or drag.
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
        self._transport.append(ctrl_box)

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
        self._volume_memory = VolumeMemory(self._vol_scale)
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
        try:
            link = _validated_https_url(url)
        except DownloadError:
            self._loaded_uri = None
            self.show_error("Recording playback requires a valid HTTPS link.")
            return
        self._load_uri(link)

    def load_file(self, path: Path) -> None:
        """Load and begin playing a local media file."""
        self._load_uri(path.resolve().as_uri())

    def _load_uri(self, uri: str) -> None:
        """Load and begin playing *uri*."""
        self.stop()
        self._loaded_uri = uri
        if self._player is None:
            self.show_error("Recording playback is unavailable.")
            return
        self._wants_playback = True
        self._player.set_property("uri", uri)
        if self._player.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.show_error()
            return
        self._play_btn.set_icon_name("media-playback-pause-symbolic")
        self._play_btn.set_sensitive(True)
        self._placeholder.set_visible(False)
        self._start_poll()

    def stop(self) -> None:
        self._loaded_uri = None
        self._buffering = self._wants_playback = False
        self._playback_generation += 1
        self._stop_poll()
        self._cancel_seek()
        self._ended = False
        if self._player is not None:
            self._player.set_state(Gst.State.NULL)
        self._duration_ns = -1
        self._play_btn.set_icon_name("media-playback-start-symbolic")
        self._play_btn.set_sensitive(False)
        self._scrubber.set_sensitive(False)
        self._scrubber.set_tooltip_text(None)
        self._display_position(0)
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
            self._load_uri(uri)

    def deactivate(self) -> None:
        """Stop playback and close any detached fullscreen presentation."""
        self.stop()
        fullscreen_window = self._fullscreen_window
        if fullscreen_window is not None:
            self._fullscreen_window = None
            fullscreen_window.close()
            self.set_fullscreened(False)

    def do_root(self) -> None:
        Gtk.Box.do_root(self)
        # Adw.NavigationSplitView reparents its content when crossing the
        # compact breakpoint. The zoom view drops its paintable on unroot.
        if self._video_view is not None and self._video_view.get_paintable() is not self._paintable:
            self._video_view.set_paintable(self._paintable)
        self._attach_bus_watch()

    def do_unroot(self) -> None:
        # A synchronous move keeps the clock and the selected clip. An actual
        # page exit stops immediately in HistoryPage, even during shutdown.
        if self._loaded_uri is not None or self._fullscreen_window is not None:
            GLib.idle_add(self._stop_if_detached, self._playback_generation)
        if self._video_view is not None:
            self._video_view.set_paintable(None)
        self._detach_bus_watch()
        Gtk.Box.do_unroot(self)

    def _stop_if_detached(self, generation: int) -> bool:
        if self.get_root() is None and self._playback_generation == generation:
            self.deactivate()
        return GLib.SOURCE_REMOVE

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
        self._muted = value <= 0
        self._volume_memory.changed(value)
        if self._player is not None:
            # playbin exposes a native `volume` property (0.0 = muted, 1.0 = 100%).
            self._player.set_property("volume", value)
            self._player.set_property("mute", self._muted)
        self._update_mute_button()

    # ------------------------------------------------------------------
    # Playback controls
    # ------------------------------------------------------------------

    def _on_play_pause(self, *_) -> None:
        if self._player is None:
            return
        # Buffering and seeks can put a playing pipeline in PAUSED temporarily.
        if self._wants_playback and not self._ended:
            self._wants_playback = False
            self._player.set_state(Gst.State.PAUSED)
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._stop_poll()
        else:
            if self._ended and self._seek_id is None:
                if not self._scrubber.get_sensitive() or not self._seek_to_ns(0):
                    self._retry_recording()
                    return
                self._ended = False
            self._wants_playback = True
            if not self._buffering:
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
        overlay = Gtk.Overlay(child=picture)
        window.set_child(overlay)
        self._overlay.remove_overlay(self._message_box)
        overlay.add_overlay(self._message_box)
        controls = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.END, css_classes=["background"]
        )
        self.remove(self._transport)
        controls.append(self._transport)
        leave = Gtk.Button(label="Exit fullscreen", halign=Gtk.Align.CENTER)
        leave.connect("clicked", self._on_fullscreen_clicked)
        controls.append(leave)
        overlay.add_overlay(controls)
        window.connect("close-request", self._on_fullscreen_close)

        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", self._on_fullscreen_key_pressed)
        window.add_controller(key_controller)

        self._fullscreen_window = window
        self.set_fullscreened(True)
        window.fullscreen()
        window.present()

    def _on_fullscreen_close(self, window):
        window.get_child().remove_overlay(self._message_box)
        self._overlay.add_overlay(self._message_box)
        self._transport.get_parent().remove(self._transport)
        self.insert_child_after(self._transport, self.get_first_child())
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
        if self._muted:
            self._volume_memory.finish(self._vol_scale)
        elif self._vol_scale.get_value() <= 0:
            self._vol_scale.set_value(self._volume_memory.level)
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

    def _seek_to_ns(self, ns: int) -> bool:
        return self._player is not None and self._player.seek_simple(
            Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE, ns
        )

    def _get_position_ns(self) -> int:
        if self._player is None:
            return 0
        ok, pos = self._player.query_position(Gst.Format.TIME)
        return pos if ok else 0

    def _on_scrubber_changed(self, scale) -> None:
        if self._updating_position or not scale.get_sensitive() or self._duration_ns <= 0:
            return
        # Show the requested time immediately, but send only the latest
        # position after a burst of pointer, touch or keyboard input.
        self._cancel_seek()
        target = int(scale.get_value() * self._duration_ns)
        self._update_time_label(target)
        self._seek_id = GLib.timeout_add(_SEEK_DELAY_MS, self._commit_seek, target)

    def _cancel_seek(self) -> None:
        if self._seek_id is not None:
            GLib.source_remove(self._seek_id)
            self._seek_id = None

    def _commit_seek(self, target: int) -> bool:
        self._seek_id = None
        if self._seek_to_ns(target):
            self._ended = False
        else:
            self._poll_position()
            root = self.get_root()
            if hasattr(root, "show_toast"):
                root.show_toast("Could not seek in this recording.")
        return GLib.SOURCE_REMOVE

    def _display_position(self, fraction) -> None:
        self._updating_position = True
        try:
            self._scrubber.set_value(fraction)
        finally:
            self._updating_position = False

    # ------------------------------------------------------------------
    # GStreamer bus messages
    # ------------------------------------------------------------------

    def _on_eos(self, *_) -> None:
        GLib.idle_add(self._handle_eos, self._playback_generation)

    def _handle_eos(self, generation: int) -> bool:
        if generation != self._playback_generation or self._seek_id is not None:
            return GLib.SOURCE_REMOVE
        self._stop_poll()
        self._ended = True
        self._buffering = self._wants_playback = False
        self._player.set_state(Gst.State.PAUSED)
        self._display_position(1.0)
        self._update_time_label(self._duration_ns if self._duration_ns > 0 else 0)
        self._play_btn.set_icon_name("media-playback-start-symbolic")
        if self._on_finished is not None:
            self._on_finished()
        return GLib.SOURCE_REMOVE

    def _on_buffering(self, _bus, message) -> None:
        if self._player is None or self._loaded_uri is None or self._ended:
            return
        buffering = message.parse_buffering() < 100
        if self._buffering != buffering:
            self._buffering = buffering
            if self._wants_playback:
                self._player.set_state(Gst.State.PAUSED if buffering else Gst.State.PLAYING)

    def _on_bus_error(self, bus, msg) -> None:
        if self._loaded_uri is not None and not self._retry_btn.get_visible():
            err, _ = msg.parse_error()
            _log.warning("GStreamer recording playback failed (code %s)", err.code)
            self.show_error()

    def _on_duration_changed(self, *_) -> None:
        if self._player is None:
            return
        ok, dur = self._player.query_duration(Gst.Format.TIME)
        if ok and 0 < dur < Gst.CLOCK_TIME_NONE:
            self._duration_ns = dur
            self._scrubber.set_increments(
                min(1, 5 * Gst.SECOND / dur), min(1, 30 * Gst.SECOND / dur)
            )
            # Some servers only support sequential reads. playbin can accept
            # a seek on those streams without actually moving the playhead.
            query = Gst.Query.new_seeking(Gst.Format.TIME)
            supported = not self._player.query(query) or query.parse_seeking()[1]
            self._scrubber.set_sensitive(supported)
            self._scrubber.set_tooltip_text(
                None if supported else "This recording does not support seeking."
            )
            if self._seek_id is None:
                self._update_time_label(self._get_position_ns())

    def _on_async_done(self, *_) -> None:
        # Preroll and seeks can complete while playback is paused and the
        # periodic position timer is stopped.
        if self._loaded_uri is not None and not self._ended:
            if self._duration_ns > 0 and not self._scrubber.get_sensitive():
                self._on_duration_changed()
            self._poll_position()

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
        if self._seek_id is not None:
            return GLib.SOURCE_CONTINUE

        # Try to learn duration if it wasn't available at load time
        # (common for HTTP streams where Content-Length is returned after buffering).
        if self._duration_ns <= 0:
            self._on_duration_changed()

        ok, pos = self._player.query_position(Gst.Format.TIME)
        if ok and pos >= 0 and self._duration_ns > 0:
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
