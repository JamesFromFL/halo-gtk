"""Opt-in native history playback qualification with synthetic local media.

Run HALO_NATIVE_MEDIA_TESTS=1 on an isolated GTK display. The actual history
player and GTK video sink decode a temporary H.264/AAC file. Audio is routed
exclusively to fakesink; no Ring client, microphone, or speaker is used.
"""

import fractions
import io
import os
import time

import av
import gi
import numpy as np
import pytest
from PIL import Image

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")

from gi.repository import Adw, Gdk, GLib, Gst, Gtk  # noqa: E402

from halo_gtk import ring_client  # noqa: E402
from halo_gtk.history_page import HistoryPage, _VideoPlayer  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("HALO_NATIVE_MEDIA_TESTS") != "1",
    reason="Requires an explicitly enabled, isolated GTK display",
)


def _wait_until(predicate, timeout=5):
    if predicate():
        return
    deadline = time.monotonic() + timeout
    loop = GLib.MainLoop()
    succeeded = False
    failure = None

    def check():
        nonlocal succeeded, failure
        try:
            succeeded = bool(predicate())
        except Exception as exc:
            failure = exc
            loop.quit()
            return GLib.SOURCE_REMOVE
        if succeeded or time.monotonic() >= deadline:
            loop.quit()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    GLib.timeout_add(10, check)
    loop.run()
    if failure is not None:
        raise failure
    assert succeeded, "Native playback did not reach the expected state"


def _write_synthetic_clip(path):
    with av.open(str(path), "w") as output:
        video = output.add_stream("libx264", rate=30)
        video.width, video.height = 320, 180
        video.pix_fmt = "yuv420p"
        video.options = {"preset": "ultrafast", "tune": "zerolatency"}
        audio = output.add_stream("aac", rate=48000)
        audio.layout = "mono"
        for index in range(60):
            pixels = np.empty((180, 320, 3), dtype=np.uint8)
            pixels[:] = (220, 35, 50) if index < 30 else (30, 170, 210)
            frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            frame.pts, frame.time_base = index, fractions.Fraction(1, 30)
            for packet in video.encode(frame):
                output.mux(packet)
            samples = np.arange(1600) + index * 1600
            tone = (0.1 * np.sin(samples * 2 * np.pi * 440 / 48000)).astype(np.float32)
            sound = av.AudioFrame.from_ndarray(tone.reshape(1, -1), format="fltp", layout="mono")
            sound.sample_rate = 48000
            sound.pts, sound.time_base = index * 1600, fractions.Fraction(1, 48000)
            for packet in audio.encode(sound):
                output.mux(packet)
        for stream in (video, audio):
            for packet in stream.encode(None):
                output.mux(packet)


def test_native_history_decodes_advances_pauses_and_cleans_up(tmp_path, monkeypatch):
    Adw.init()
    Gst.init(None)
    assert Gdk.Display.get_default() is not None, "An isolated GTK display must be running"
    assert ring_client.get_client() is None

    def reject_client(*_args, **_kwargs):
        pytest.fail("Native media qualification must not construct a Ring client")

    monkeypatch.setattr(ring_client.RingClient, "__init__", reject_client)
    clip = tmp_path / "synthetic-h264-aac.mp4"
    _write_synthetic_clip(clip)
    ended = []
    audio_buffers = []
    errors = []
    view = _VideoPlayer(on_finished=lambda: ended.append(True))
    window = Adw.Window(default_width=640, default_height=480)
    window.set_content(view)
    assert view._player is not None
    audio_sink = Gst.ElementFactory.make("fakesink", "silent-audio")
    assert audio_sink is not None
    audio_sink.set_property("sync", True)
    audio_sink.set_property("signal-handoffs", True)
    audio_sink.connect("handoff", lambda *_: audio_buffers.append(True))
    view._player.set_property("audio-sink", audio_sink)
    video_sink = view._player.get_property("video-sink")
    assert video_sink.get_factory().get_name() == "gtk4paintablesink"
    error_handler = view._bus.connect(
        "message::error", lambda _bus, message: errors.append(message.parse_error()[0])
    )
    try:
        window.present()
        view.load_file(clip)
        assert view._play_btn.get_sensitive()
        _wait_until(view._scrubber.get_sensitive)
        _wait_until(lambda: view._get_position_ns() >= 200_000_000 and bool(audio_buffers))
        assert view._player.get_property("current-uri") == clip.as_uri()
        _wait_until(lambda: view._paintable.get_intrinsic_width() == 320)
        first_frame = view.get_current_frame_png()
        assert first_frame is not None
        with Image.open(io.BytesIO(first_frame)) as image:
            assert image.size == (320, 180)
            first_colour = image.convert("RGB").getpixel((160, 90))
        assert first_colour[0] > first_colour[2]

        view._play_btn.emit("clicked")
        _wait_until(lambda: view._player.get_state(0)[1] == Gst.State.PAUSED)
        paused_at = view._get_position_ns()
        time.sleep(0.08)
        assert abs(view._get_position_ns() - paused_at) < 50_000_000
        view._play_btn.emit("clicked")
        _wait_until(lambda: view._get_position_ns() >= 1_250_000_000)
        second_frame = view.get_current_frame_png()
        assert second_frame is not None and second_frame != first_frame
        with Image.open(io.BytesIO(second_frame)) as image:
            second_colour = image.convert("RGB").getpixel((160, 90))
        assert second_colour[2] > second_colour[0]
        _wait_until(lambda: bool(ended))
        assert ended == [True]
        assert view._poll_id is None
        assert view._scrubber.get_value() == 1.0
        assert not errors
        view._play_btn.emit("clicked")
        _wait_until(lambda: 0 < view._get_position_ns() < Gst.SECOND)
        assert view._poll_id is not None
        assert ended == [True]

        # Reusing the same native player must still stop cleanly mid-clip.
        view.load_file(clip)
        _wait_until(lambda: view._get_position_ns() >= 100_000_000)
        view.deactivate()
        assert view._player.get_state(Gst.SECOND)[1] == Gst.State.NULL
        assert view._poll_id is None
        assert view._placeholder.get_visible()
    finally:
        view.deactivate()
        view._bus.disconnect(error_handler)
        # Explicitly unroot: destroy() does not unparent children while this
        # test still holds a reference to the native window.
        window.set_content(None)
        window.destroy()
    assert not view._bus_handlers
    assert ring_client.get_client() is None


def _displayed_pixel(view):
    """Read the middle of the actual embedded widget, independent of playbin."""
    snapshot = Gtk.Snapshot.new()
    view.get_parent().snapshot_child(view, snapshot)
    node = snapshot.to_node()
    assert node is not None, "The embedded player painted no video"
    renderer = view.get_native().get_renderer()
    texture = renderer.render_texture(node, None)
    with Image.open(io.BytesIO(texture.save_to_png_bytes().get_data())) as frame:
        return frame.convert("RGB").getpixel((frame.width // 2, frame.height // 2))


def test_native_activity_video_survives_compact_layout_and_stops_on_back(tmp_path):
    Adw.init()
    Gst.init(None)
    assert ring_client.get_client() is None
    clip = tmp_path / "activity.mp4"
    _write_synthetic_clip(clip)
    page = HistoryPage()
    player = page._player
    video = player._video_view
    split = page.split_view
    window = Adw.Window(content=page, default_width=900, default_height=680)
    audio = Gst.ElementFactory.make("fakesink")
    audio.set_property("sync", True)
    player._player.set_property("audio-sink", audio)
    ended = []
    player._on_finished = lambda: ended.append(True)
    try:
        window.present()
        _wait_until(video.get_mapped)
        split.set_collapsed(True)
        split.set_show_content(True)
        _wait_until(lambda: video.get_mapped() and video.get_width() > 0)
        player.load_file(clip)
        _wait_until(lambda: player._get_position_ns() >= 200_000_000)
        assert player._paintable.get_intrinsic_width() == 320
        red, _, blue = _displayed_pixel(video)
        assert red > blue

        # Reparent while paused, then verify that playback continues on the
        # same pipeline and only one completion callback is delivered.
        player._on_play_pause()
        _wait_until(lambda: player._player.get_state(0)[1] == Gst.State.PAUSED)
        position = player._get_position_ns()
        handler_count = len(player._bus_handlers)
        assert handler_count > 0
        for compact in (False, True, False):
            split.set_collapsed(compact)
            _wait_until(lambda: video.get_mapped() and video.get_width() > 0)
            assert video.get_paintable() is player._paintable
            assert len(player._bus_handlers) == handler_count
            assert len(video._paintable_handlers) == 2
        assert player._get_position_ns() == position
        player._on_play_pause()
        _wait_until(lambda: player._get_position_ns() >= 1_250_000_000)
        red, _, blue = _displayed_pixel(video)
        assert blue > red
        _wait_until(lambda: bool(ended))
        assert ended == [True]

        player.load_file(clip)
        _wait_until(lambda: player._get_position_ns() >= 100_000_000)
        split.set_collapsed(True)
        _wait_until(lambda: player._get_position_ns() >= 300_000_000)
        generation = page._playback_request_generation
        split.set_show_content(False)
        _wait_until(lambda: player._player.get_state(0)[1] == Gst.State.NULL)
        assert page._playback_request_generation > generation
        assert player._poll_id is None
    finally:
        page.on_page_hidden()
        window.set_content(None)
        window.destroy()
    assert not player._bus_handlers
    assert video.get_paintable() is None


def test_native_recording_seeks_change_frames_and_do_not_leak_to_next_clip(tmp_path, monkeypatch):
    Adw.init()
    Gst.init(None)
    clip = tmp_path / "seek.mp4"
    _write_synthetic_clip(clip)
    view = _VideoPlayer()
    window = Adw.Window(content=view, default_width=640, default_height=480)
    audio = Gst.ElementFactory.make("fakesink")
    audio.set_property("sync", True)
    view._player.set_property("audio-sink", audio)
    seeks = []
    original = view._seek_to_ns

    def seek(target):
        seeks.append(target)
        return original(target)

    monkeypatch.setattr(view, "_seek_to_ns", seek)
    try:
        window.present()
        view.load_file(clip)
        bar = view._scrubber
        _wait_until(lambda: bar.get_sensitive() and view._get_position_ns() > 100_000_000)
        view._on_play_pause()
        _wait_until(lambda: view._player.get_state(0)[1] == Gst.State.PAUSED)
        red, _, blue = _displayed_pixel(view._video_view)
        assert red > blue

        # GTK can claim the drag after press without delivering a release to
        # a competing capture gesture. The scale's changes must be sufficient.
        for controller in bar.observe_controllers():
            if (
                isinstance(controller, Gtk.GestureClick)
                and controller.get_propagation_phase() == Gtk.PropagationPhase.CAPTURE
            ):
                controller.emit("pressed", 1, 30.0, 4.0)
        for fraction in (0.30, 0.45, 0.75):
            bar.emit("change-value", Gtk.ScrollType.JUMP, fraction)
        view._poll_position()
        assert bar.get_value() == pytest.approx(0.75)
        _wait_until(lambda: abs(view._get_position_ns() - 1_500_000_000) < 50_000_000)
        _wait_until(lambda: _displayed_pixel(view._video_view)[2] > 150)
        assert view._player.get_state(0)[1] == Gst.State.PAUSED
        assert seeks == [int(view._duration_ns * 0.75)]

        view._on_fullscreen_clicked()
        _wait_until(lambda: view._fullscreen_window.get_mapped())
        assert bar.get_root() is view._fullscreen_window
        assert view._play_btn.get_root() is view._fullscreen_window
        assert view._placeholder.get_root() is view._fullscreen_window
        assert view._retry_btn.get_root() is view._fullscreen_window
        picture = view._fullscreen_window.get_child().get_child()
        _wait_until(lambda: picture.get_width() > 0 and _displayed_pixel(picture)[2] > 150)
        bar.set_value(0.15)
        _wait_until(lambda: _displayed_pixel(picture)[0] > 150)
        assert abs(view._get_position_ns() - 300_000_000) < 50_000_000
        view._on_fullscreen_clicked()
        _wait_until(lambda: view._fullscreen_window is None)
        assert bar.get_root() is window
        assert view._placeholder.get_root() is window
        view._on_play_pause()
        bar.set_value(0.6)
        _wait_until(lambda: view._get_position_ns() > 1_200_000_000)
        _wait_until(lambda: view._get_position_ns() > 1_350_000_000)
        assert view._player.get_state(0)[1] == Gst.State.PLAYING
        assert len(seeks) == 3

        bar.set_value(0.85)
        view.load_file(clip)
        _wait_until(lambda: view._get_position_ns() >= 200_000_000)
        assert view._get_position_ns() < Gst.SECOND
        assert len(seeks) == 3
    finally:
        view.deactivate()
        window.set_content(None)
        window.destroy()


def test_native_recording_error_stops_and_retry_reopens_selected_recording(tmp_path):
    Adw.init()
    Gst.init(None)
    missing = tmp_path / "unavailable.mp4"
    clip = tmp_path / "restored.mp4"
    _write_synthetic_clip(clip)
    view = _VideoPlayer(on_retry=lambda: view.load_file(clip))
    window = Adw.Window(content=view)
    view._player.set_property("audio-sink", Gst.ElementFactory.make("fakesink"))
    try:
        window.present()
        view.load_file(missing)
        _wait_until(view._retry_btn.get_visible)
        assert view._player.get_state(Gst.SECOND)[1] == Gst.State.NULL
        assert view._poll_id is None and not view._play_btn.get_sensitive()
        assert view._placeholder.get_label() == "Could not play this recording."
        view._retry_btn.emit("clicked")
        _wait_until(lambda: view._get_position_ns() > 0 and view._duration_ns > 0)
        assert not view._retry_btn.get_visible()
        view._on_play_pause()
        sought = []
        seek = view._seek_to_ns

        def record_seek(value):
            sought.append(value)
            return seek(value)

        view._seek_to_ns = record_seek
        view._scrubber.emit("move-slider", Gtk.ScrollType.STEP_FORWARD)
        _wait_until(lambda: bool(sought))
        assert len(sought) == 1 and sought[0] > 0
        view._display_position(0.3)
        assert view._seek_id is None and len(sought) == 1
    finally:
        view.deactivate()
        window.destroy()


def test_native_live_audio_failure_preserves_video_and_can_reopen_output(monkeypatch):
    from types import SimpleNamespace

    from halo_gtk import live_stream

    Adw.init()
    Gst.init(None)
    monkeypatch.setattr(
        live_stream, "_audio_sink_description", lambda: "fakesink name=asink sync=false"
    )
    view = live_stream.LiveStreamView()
    view._resources = SimpleNamespace(token=view._stream_token)
    monkeypatch.setattr(view, "_privacy_current", lambda *_: True)
    try:
        view._pipeline.set_state(Gst.State.PLAYING)
        view.set_volume(0)
        assert view._audio_pipeline is None
        view.set_volume(0.5)
        _wait_until(lambda: view._audio_watch is not None)
        old_bus = view._audio_watch[0]
        message = Gst.Message.new_error(
            view._audio_pipeline, GLib.Error("synthetic output failure"), ""
        )
        old_bus.post(message)
        _wait_until(lambda: view._audio_pipeline is None)
        caps = Gst.Caps.from_string("video/x-raw,format=RGB,width=16,height=16,framerate=10/1")
        view._video_appsrc.set_property("caps", caps)
        assert (
            view._video_appsrc.emit("push-buffer", Gst.Buffer.new_wrapped(bytes(16 * 16 * 3)))
            == Gst.FlowReturn.OK
        )
        _wait_until(lambda: view._paintable.get_intrinsic_width() == 16)
        view.set_volume(0.5)
        _wait_until(lambda: view._audio_watch is not None)
        assert view._audio_watch[0] != old_bus
        view._on_audio_error(old_bus, message, view._stream_token)
        assert view._audio_pipeline is not None
    finally:
        view._stop_audio_output()
        view._pipeline.set_state(Gst.State.NULL)
        view._detach_bus_watch()


def test_stopped_stream_releases_video_objects_before_worker_references_disappear(monkeypatch):
    from halo_gtk import live_stream

    Adw.init()
    Gst.init(None)
    view = live_stream.LiveStreamView()
    # Simulate a retained worker reference while GTK retires this generation.
    retained = [view]
    view.stop()
    view.stop()
    assert retained[0].get_first_child() is None
    assert all(
        value is None
        for value in (
            view._video_appsrc,
            view._paintable,
            view._pipeline,
            view._bus,
            view._video_picture,
            view._status_label,
        )
    )
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda *_: None)
    try:
        view.start_for_device(object())
        assert view.get_first_child() is not None
        assert view._video_picture.get_paintable() is view._paintable
    finally:
        view.stop()


@pytest.mark.parametrize("case", ["failed-close", "cancelled-start", "managed"])
def test_native_live_view_is_finalized_on_gtk_after_worker_cleanup(monkeypatch, case):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import aiortc

    from halo_gtk import live_sessions, live_stream
    from tests.privacy_helpers import grant
    from tests.test_live_stream_lifecycle import FakeStartPeerConnection

    Adw.init()
    Gst.init(None)
    device = SimpleNamespace(
        id=1,
        name="Fixture",
        get_ice_servers=lambda: [],
        generate_async_webrtc_stream=AsyncMock(),
        close_webrtc_stream=AsyncMock(),
    )
    started = threading.Event()

    async def blocked_start(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    if case == "cancelled-start":
        device.generate_async_webrtc_stream = blocked_start
    disposed = []
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    manager = live_sessions.LiveSessionManager()
    monkeypatch.setattr(aiortc, "RTCPeerConnection", FakeStartPeerConnection)
    with ThreadPoolExecutor(max_workers=1) as worker:
        running = worker.submit(loop.run_forever)
        client = grant(
            SimpleNamespace(
                submit=lambda coro: asyncio.run_coroutine_threadsafe(coro, loop),
                retain_media_resources=lambda _: None,
                release_media_resources=lambda _: None,
            ),
            device,
        )
        monkeypatch.setattr(ring_client, "get_client", lambda: client)
        try:
            if case == "managed":
                view = manager.acquire(device, owner="fixture").view
            else:
                view = live_stream.LiveStreamView()
                view.start_for_device(device)
            view.weak_ref(lambda: disposed.append(threading.get_ident()))
            resources = view._resources
            if case == "cancelled-start":
                assert started.wait(3)
            else:
                resources.start_future.result(timeout=3)
            if case == "failed-close":
                resources.pc.handlers.clear()
                device.generate_async_webrtc_stream.reset_mock()
                device.close_webrtc_stream.side_effect = RuntimeError("synthetic close failure")
            # Make the worker drop the last privacy callback only after
            # GTK has detached the widget and returned from stop.
            loop.call_soon_threadsafe(ready.wait, 3)
            if case == "managed":
                manager.release(device.id, owner="fixture")
            else:
                view.stop()
            del view
            ready.set()
            resources.closed.result(timeout=3)
            client.submit(asyncio.sleep(0)).result(timeout=3)
            assert not disposed
            # A closed peer, late SDK callback or completed Future may live
            # beyond teardown. None may keep the GTK wrapper alive.
            _wait_until(lambda: disposed and not manager.active_count())
            assert disposed == [threading.get_ident()]
            if case == "managed":
                resources.pc.handlers["track"](SimpleNamespace(kind="video"))
            elif case == "failed-close":
                assert resources.cleanup_failed
        finally:
            ready.set()
            loop.call_soon_threadsafe(loop.stop)
            running.result(timeout=3)
            loop.close()
