"""Real SDK heartbeat and decoded-frame scheduling without a camera or an account."""

import asyncio
import gc
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiortc
import pytest
from aiortc.mediastreams import MediaStreamError
from ring_doorbell import webrtcstream
from ring_doorbell.doorbot import RingDoorBell

from halo_gtk import live_stream
from halo_gtk.camera_privacy import CameraPrivacy, ring_privacy_receipt
from halo_gtk.live_sessions import LiveStreamSession, StreamState
from halo_gtk.live_stream import LiveStreamView, _StreamResources
from halo_gtk.stream_timing import StreamTiming
from tests.test_live_stream_lifecycle import (
    FakeDevice,
    FakeMicrophoneTrack,
    FakeStartPeerConnection,
    LoopClient,
    make_bare_view,
)


@pytest.mark.asyncio
async def test_sdk_pinger_survives_fifteen_minutes_of_owned_live_video(monkeypatch):
    now = [0.0]
    sent, renewals = [], []
    clock = SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])

    class Device(FakeDevice):
        name = "Synthetic camera"
        _webrtc_streams = {}

        def get_ice_servers(self):
            return []

        async def generate_async_webrtc_stream(self, offer, key, callback, *, keep_alive_timeout):
            assert keep_alive_timeout == 300
            stream = webrtcstream.RingWebRtcStream(None, 1, keep_alive_timeout=keep_alive_timeout)
            self._webrtc_streams[key] = stream
            stream.dialog_id = stream.session_id = "synthetic"
            stream.websocket = SimpleNamespace(send=send)
            await stream.keep_alive()

        async def keep_alive_webrtc_stream(self, key):
            renewals.append((now[0], key))
            await RingDoorBell.keep_alive_webrtc_stream(self, key)

    async def send(_packet):
        sent.append(now[0])
        if now[0] >= 900:
            resources.sdk_stream.is_alive = False

    async def advance(seconds):
        now[0] += seconds
        resources.last_frame_at = now[0]
        if now[0] % 60 == 0:
            policy.observe(ring_privacy_receipt([device], now[0]))
        await asyncio.sleep(0)  # Give the real privacy/renewal watchdog its turn.

    async def watchdog_tick(_seconds):
        await asyncio.sleep(0)

    monkeypatch.setattr(aiortc, "RTCPeerConnection", FakeStartPeerConnection)
    monkeypatch.setattr(live_stream, "MicrophoneTrack", FakeMicrophoneTrack)
    monkeypatch.setattr(live_stream, "time", clock)
    monkeypatch.setattr(webrtcstream, "time", clock)
    monkeypatch.setattr(
        webrtcstream, "asyncio", SimpleNamespace(Event=asyncio.Event, sleep=advance)
    )
    monkeypatch.setattr(
        live_stream, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": watchdog_tick})
    )
    device = Device()
    resources = _StreamResources(1, device, LoopClient(), "owned", admitted_at=0.0)
    view = make_bare_view(resources)
    policy = resources.client.camera_privacy = CameraPrivacy(clock=clock.monotonic)
    policy.observe(ring_privacy_receipt([device], now[0]))
    resources.privacy_lease = policy.acquire(device, "live")
    await view._async_start(resources)
    try:
        await asyncio.wait_for(resources.sdk_stream.pinger(), 2)
        assert len(sent) == 180 and sent[-1] == 900
        assert renewals == [(second, "owned") for second in range(60, 901, 60)]
    finally:
        await resources.cleanup()
    assert resources.renew_at is None and not resources.tasks
    assert device.closed_sessions == ["owned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stop", "permission", "account", "view", "sdk", "ended"])
async def test_heartbeat_never_renews_after_ownership_or_permission_loss(change):
    device = FakeDevice()
    stream = SimpleNamespace(is_alive=True)
    device._webrtc_streams = {"owned": stream}
    device.keep_alive_webrtc_stream = AsyncMock()
    resources = _StreamResources(
        1, device, LoopClient(), "owned", sdk_stream=stream, renew_at=60, ring_session_started=True
    )
    view = make_bare_view(resources)
    if change == "stop":
        view._pipeline = view._bus = None
        view._bus_handlers = []
        view.stop()
    elif change == "permission":
        resources.client.camera_privacy.invalidate()
    elif change == "account":
        resources.client._preview_is_current = lambda: False
    elif change == "view":
        view._stream_token += 1
    elif change == "sdk":
        device._webrtc_streams["owned"] = SimpleNamespace(is_alive=True)
    else:
        stream.is_alive = False
    await view._renew_heartbeat(resources, 60)
    assert resources.renew_at is None
    device.keep_alive_webrtc_stream.assert_not_awaited()
    await asyncio.gather(*resources.client.tasks)
    await resources.cleanup()
    if change == "sdk":
        assert not device.closed_sessions


@pytest.mark.parametrize("state", [StreamState.WAITING, StreamState.STOPPED, StreamState.ACTIVE])
def test_abandoned_views_release_real_gstreamer_bus_and_frames(state):
    Gst = live_stream.Gst
    Gst.init(None)
    refs, buses = [], []

    def abandon():
        view = LiveStreamView.__new__(LiveStreamView)
        view._stream_token = 1
        view._closing = False
        view._pipeline = view._resources = None
        view._last_frame_rgb = object()
        view._bus = Gst.Bus.new()
        view._bus_handlers = []
        view._video_picture = SimpleNamespace(set_paintable=Mock())
        view._set_status = lambda *_: None
        view.get_parent = lambda: None
        view._attach_bus_watch()
        session = LiveStreamSession(SimpleNamespace(id=1), view, state=state)
        view.set_on_stream_state_changed(
            lambda result: setattr(session, "state", StreamState(result))
        )
        refs.append(weakref.ref(view))
        buses.append(view._bus)
        if state == StreamState.ACTIVE:
            view._on_stream_terminal(1, "stopped", "Ended")
            assert session.state == StreamState.STOPPED
        else:
            session.stop()
        assert view._on_stream_state_changed_cb is None and not view._bus_handlers
        assert view._last_frame_rgb is None
        view._video_picture.set_paintable.assert_called_once_with(None)

    for _ in range(20):
        abandon()
    gc.collect()
    assert all(ref() is None for ref in refs)


@pytest.mark.asyncio
async def test_decoded_burst_skips_old_frames_and_yields_to_control_traffic(monkeypatch):
    import av

    Gst = live_stream.Gst
    Gst.init(None)
    timing = StreamTiming()
    timing.set_enabled(True)
    monkeypatch.setattr(live_stream, "timings", timing)
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda *_: None)
    converted, control = [], []
    frame = av.VideoFrame(1920, 1080, "yuv420p")
    for plane in frame.planes:
        plane.update(bytes(plane.buffer_size))

    class Burst:
        index = 0

        async def recv(self):
            if self.index == 30:
                raise MediaStreamError
            index = self.index
            self.index += 1

            def convert(**kwargs):
                converted.append(index)
                asyncio.get_running_loop().call_soon(lambda: control.append(len(converted)))
                return frame.to_ndarray(**kwargs)

            return SimpleNamespace(to_ndarray=convert)

    resources = _StreamResources(1, FakeDevice(), object(), "burst")
    view = make_bare_view(resources)
    view._video_appsrc = SimpleNamespace(
        set_property=lambda *_: None, emit=lambda *_: Gst.FlowReturn.OK
    )
    await view._receive_frames(Burst(), resources)
    assert converted == [28, 29]
    assert control == [1, 2]
    assert not resources.tasks
    summary = "\n".join(timing.summary())
    assert "discarded decoded video frames: 28" in summary
    assert "Event loop delay" in summary and "Decoded video queue age" in summary


@pytest.mark.asyncio
async def test_retired_receiver_does_not_republish_converted_frame(monkeypatch):
    import numpy as np

    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda *_: None)
    resources = _StreamResources(1, FakeDevice(), LoopClient(), "retired")
    view = make_bare_view(resources)
    view._pipeline = view._bus = None
    view._bus_handlers = []
    source = view._video_appsrc = Mock()

    def convert(**_kwargs):
        view.stop()
        return np.zeros((2, 4, 3), dtype=np.uint8)

    frames = [SimpleNamespace(to_ndarray=convert)]

    async def recv():
        if not frames:
            raise MediaStreamError
        return frames.pop()

    await view._receive_frames(SimpleNamespace(recv=recv), resources)
    await asyncio.gather(*resources.client.tasks)
    assert view._last_frame_rgb is None and not resources.tasks
    assert view._video_appsrc is None
    source.emit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code, logged",
    [(0, "0"), ("0", "0"), (401, "401"), ("-10", "-10"), ("401 Private", "unknown")],
)
async def test_explicit_ring_close_code_retires_view_without_stall_timeout(
    monkeypatch, caplog, code, logged
):
    messages, idle = [], []
    device = FakeDevice()
    device.name = "Camera"
    device.get_ice_servers = lambda: []

    async def start(_sdp, _session, on_message, **_kw):
        messages.append(on_message)

    device.generate_async_webrtc_stream = start
    resources = _StreamResources(1, device, LoopClient(), "session")
    view = make_bare_view(resources)
    monkeypatch.setattr(aiortc, "RTCPeerConnection", FakeStartPeerConnection)
    monkeypatch.setattr(live_stream, "MicrophoneTrack", FakeMicrophoneTrack)
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda *args: idle.append(args))
    await view._async_start(resources)
    try:
        messages[0](webrtcstream.RingWebRtcMessage())
        await asyncio.sleep(0)
        assert not resources.cleanup_started
        messages[0](webrtcstream.RingWebRtcMessage(error_code=code, error_message="Private reason"))
        await asyncio.wait_for(resources.cleanup_complete.wait(), 0.25)
        assert view._resources is None and resources.recovery_at is None
        assert len(idle) == 1 and idle[0][1:3] == (1, "failed")
        assert idle[0][3] == "Ring ended the stream. Select Play to retry."
        assert f"Ring ended the stream (code={logged})" in caplog.text
        assert "Private" not in caplog.text
        assert device.closed_sessions == ["session"]
    finally:
        await resources.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["wired", "continue", "ignore", "revoked"])
async def test_battery_stream_requires_current_keep_watching(monkeypatch, action):
    now = [100.0]
    actions = []
    monkeypatch.setattr(live_stream, "privacy_time", lambda: now[0], raising=False)
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda callback, *args: callback(*args))
    device = FakeDevice()
    device.name = "Camera"
    resources = _StreamResources(1, device, LoopClient(), "synthetic")
    view = make_bare_view(resources)
    device._attrs["battery_present"] = action != "wired"
    view._on_stream_terminal = lambda *_: False
    view._media_authority = None
    view._battery_toast = None
    timeouts = []

    def show_toast(title, *, button_label, callback, timeout=6, reminder=False):
        assert reminder
        actions.append(callback)
        timeouts.append(timeout)
        return SimpleNamespace(
            set_timeout=lambda value: timeouts.append(value), dismiss=lambda: None
        )

    root = SimpleNamespace(show_toast=show_toast)
    view.get_root = lambda: root
    view._begin_battery_watch(resources)
    # Simulate both an on-time reminder and a delayed GTK callback.
    now[0] += 510 if action == "ignore" else 550.25
    await view._check_battery_watch(resources)
    await view._check_battery_watch(resources)
    if action == "wired":
        assert not actions
        now[0] += 1200
        await view._check_battery_watch(resources)
        assert not resources.cleanup_started
        return
    assert len(actions) == 1 and not resources.cleanup_started
    assert timeouts == [90 if action == "ignore" else 50]
    if action == "continue":
        actions[0]()
    if action == "revoked":
        resources.client.camera_privacy.invalidate()
        actions[0]()
    now[0] = 700.0
    await view._check_battery_watch(resources)
    if action == "continue":
        assert not resources.cleanup_started
        now[0] += 600
        await view._check_battery_watch(resources)
    assert resources.closed.done() and view._resources is None
    actions[0]()
    assert view._resources is None


@pytest.mark.asyncio
async def test_renew_restarts_only_completed_current_sdk_pinger():
    device = FakeDevice()
    stream = SimpleNamespace(is_alive=True, websocket=object(), pinger=AsyncMock())
    stream.ping_task = asyncio.create_task(asyncio.sleep(0))
    await stream.ping_task
    device._webrtc_streams = {"owned": stream}
    device.keep_alive_webrtc_stream = AsyncMock()
    resources = _StreamResources(
        1, device, LoopClient(), "owned", sdk_stream=stream, renew_at=60, ring_session_started=True
    )
    view = make_bare_view(resources)
    await view._renew_heartbeat(resources, 60)
    await view._renew_heartbeat(resources, 120)
    await stream.ping_task
    stream.pinger.assert_awaited_once()
    stream.is_alive = False
    await view._renew_heartbeat(resources, 180)
    stream.pinger.assert_awaited_once()
    await resources.cleanup()


@pytest.mark.parametrize(
    ("height", "tag", "expected"),
    [(720, 2, "ITU709"), (1080, 2, "ITU709"), (480, 2, None), (720, 5, None), (1080, 1, None)],
)
def test_video_conversion_defaults_only_untagged_hd_to_bt709(height, tag, expected):
    frame = SimpleNamespace(height=height, colorspace=tag, to_ndarray=Mock(return_value="rgb"))
    assert live_stream._video_rgb(frame) == "rgb"
    assert frame.to_ndarray.call_args.kwargs.get("src_colorspace") == expected
