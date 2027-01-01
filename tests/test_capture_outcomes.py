import asyncio
from types import SimpleNamespace

import pytest

from halo_gtk import live_stream, ring_media
from halo_gtk.live_stream import LiveStreamView, _StreamResources
from tests.privacy_helpers import grant


@pytest.fixture
def fake_input(monkeypatch):
    now = [10.0]
    states = []
    pipeline = SimpleNamespace(
        get_by_name=lambda _: object(),
        set_state=states.append,
        get_bus=lambda: SimpleNamespace(timed_pop_filtered=lambda *_: None),
    )
    monkeypatch.setattr(ring_media.Gst, "parse_launch", lambda _: pipeline)
    monkeypatch.setattr(ring_media, "privacy_time", lambda: now[0])
    track = ring_media.MicrophoneTrack()
    data = [None]
    monkeypatch.setattr(track, "_pull_sample_blocking", lambda *_: data[0])
    return SimpleNamespace(track=track, now=now, data=data, states=states)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sample", [None, b"", b"x", b"xx"])
async def test_no_complete_input_never_reports_ready_and_stops_without_more_pulls(
    fake_input, bad_sample
):
    track = fake_input.track
    outcomes = []
    track.set_on_capture_ready(lambda: outcomes.append("active"))
    track.set_on_capture_error(lambda: outcomes.append("failed"))
    await track.start_capture()
    monitor = track._capture_monitor
    fake_input.data[0] = bad_sample
    if bad_sample == b"xx":
        # One valid sample cannot fill an outgoing frame by itself.
        chunks = iter((bad_sample, None))
        track._pull_sample_blocking = lambda *_: next(chunks, None)
    assert not any(bytes((await track.recv()).planes[0]))
    assert outcomes == []
    fake_input.now[0] += ring_media.MIC_START_TIMEOUT
    await asyncio.wait_for(monitor, 0.5)
    assert outcomes == ["failed"]
    assert not track._active and not track._pending_pcm
    assert fake_input.states == [ring_media.Gst.State.PLAYING, ring_media.Gst.State.NULL]


@pytest.mark.asyncio
async def test_quiet_input_activates_talk_once_and_stall_releases_capture(monkeypatch, fake_input):
    outcomes = []
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda callback: callback())

    async def activate(*_):
        pass

    monkeypatch.setattr(live_stream, "activate_ring_camera_speaker", activate)
    device = SimpleNamespace(id=1)
    client = grant(object(), device)
    track = fake_input.track
    resources = _StreamResources(
        token=1,
        device=device,
        client=client,
        session_id="fake",
        mic_track=track,
        connected=True,
        talkback_generation=1,
        talkback_requested=True,
        talkback_callback=outcomes.append,
        privacy_lease=client.camera_privacy.acquire(device, "live"),
    )
    view = LiveStreamView.__new__(LiveStreamView)
    view._resources, view._stream_token, view._closing = resources, 1, False
    view._talkback_outcome(resources, 1, "starting")
    await view._async_start_talking(resources, 1)
    assert not any(bytes((await track.recv()).planes[0]))
    assert outcomes == ["starting"]
    fake_input.data[0] = bytes(ring_media.MIC_FRAME_BYTES)
    for _ in range(4):
        fake_input.now[0] += ring_media.MIC_STALL_TIMEOUT / 2
        assert not any(bytes((await track.recv()).planes[0]))
    assert outcomes == ["starting", "active"]
    fake_input.data[0] = None
    fake_input.now[0] += ring_media.MIC_STALL_TIMEOUT
    await track.recv()
    assert outcomes == ["starting", "active", "failed"]
    assert not resources.talkback_requested and track._mic_pipeline is None
    assert fake_input.states[-1] == ring_media.Gst.State.NULL

    # A new hold can capture again. No input is restarted automatically.
    fake_input.data[0] = b"ab" * ring_media.MIC_SAMPLES
    resources.talkback_generation = 2
    resources.talkback_requested = True
    await view._async_start_talking(resources, 2)
    assert bytes((await track.recv()).planes[0]) == fake_input.data[0]
    assert outcomes[-1] == "active"
    await track.stop_capture()


@pytest.mark.asyncio
async def test_late_capture_error_stops_pipeline_and_reports_once(monkeypatch):
    messages = []
    outcomes = []
    states = []
    polled = asyncio.Event()

    class Bus:
        def timed_pop_filtered(self, timeout, _types):
            assert timeout == 0
            polled.set()
            return messages.pop() if messages else None

    pipeline = SimpleNamespace(
        get_by_name=lambda _name: object(),
        set_state=states.append,
        get_bus=Bus,
    )
    monkeypatch.setattr(ring_media.Gst, "parse_launch", lambda _description: pipeline)
    track = ring_media.MicrophoneTrack()
    track.set_on_capture_error(lambda: outcomes.append("failed"))
    await track.start_capture()
    await asyncio.wait_for(polled.wait(), 0.5)
    messages.append(object())
    async with asyncio.timeout(0.5):
        while track._active:
            await asyncio.sleep(0.01)
    assert outcomes == ["failed"]
    assert track._mic_pipeline is None
    assert states[-1] == ring_media.Gst.State.NULL
    await track.stop_capture()
    assert track._capture_monitor is None


@pytest.mark.asyncio
async def test_stop_cancels_bus_monitor_without_false_failure(monkeypatch):
    bus = SimpleNamespace(timed_pop_filtered=lambda *_args: None)
    pipeline = SimpleNamespace(
        get_by_name=lambda _: object(), set_state=lambda _: None, get_bus=lambda: bus
    )
    monkeypatch.setattr(ring_media.Gst, "parse_launch", lambda _: pipeline)
    outcomes = []
    track = ring_media.MicrophoneTrack()
    track.set_on_capture_error(lambda: outcomes.append("failed"))
    await track.start_capture()
    task = track._capture_monitor
    await asyncio.sleep(0)
    await track.stop_capture()
    assert task.done() and outcomes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["speaker", "capture"])
async def test_start_failure_produces_current_ui_outcome(monkeypatch, failure):
    callbacks = []
    outcomes = []
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda callback: callbacks.append(callback))

    async def activate(*_):
        if failure == "speaker":
            raise RuntimeError("unavailable")

    async def capture():
        if failure == "capture":
            raise RuntimeError("unavailable")

    monkeypatch.setattr(live_stream, "activate_ring_camera_speaker", activate)
    resources = _StreamResources(
        token=1,
        device=SimpleNamespace(id=1),
        client=object(),
        session_id="fake",
        mic_track=SimpleNamespace(start_capture=capture),
        connected=True,
        talkback_generation=1,
        talkback_requested=True,
        talkback_callback=outcomes.append,
    )
    resources.client = grant(resources.client, resources.device)
    resources.privacy_lease = resources.client.camera_privacy.acquire(resources.device, "live")
    view = LiveStreamView.__new__(LiveStreamView)
    view._resources = resources
    view._stream_token = 1
    view._closing = False
    await view._async_start_talking(resources, 1)
    for callback in callbacks:
        callback()
    assert outcomes == ["failed"]
    assert not resources.talkback_requested


def test_stale_capture_result_cannot_change_new_request(monkeypatch):
    callbacks = []
    outcomes = []
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda callback: callbacks.append(callback))
    resources = _StreamResources(
        token=1,
        device=object(),
        client=object(),
        session_id="fake",
        talkback_generation=1,
        talkback_requested=True,
        talkback_callback=outcomes.append,
    )
    view = LiveStreamView.__new__(LiveStreamView)
    view._resources = resources
    view._stream_token = 1
    view._closing = False
    view._talkback_outcome(resources, 1, "failed")
    resources.talkback_generation = 2
    callbacks[0]()
    assert outcomes == []


def test_native_appsrc_does_not_accumulate_obsolete_video():
    Gst = live_stream.Gst
    Gst.init(None)
    pipeline = Gst.parse_launch(
        live_stream.VIDEO_SOURCE + "! identity sleep-time=10000 ! fakesink sync=false async=false"
    )
    source = pipeline.get_by_name("vsrc")
    source.set_property(
        "caps", Gst.Caps.from_string("video/x-raw,format=RGB,width=320,height=180,framerate=30/1")
    )
    pipeline.set_state(Gst.State.PLAYING)
    try:
        for _index in range(100):
            source.emit("push-buffer", Gst.Buffer.new_wrapped(bytes(320 * 180 * 3)))
        assert source.get_property("current-level-buffers") <= 2
        assert source.get_property("current-level-bytes") <= 2 * 320 * 180 * 3
    finally:
        pipeline.set_state(Gst.State.NULL)


def test_native_audio_source_keeps_its_separate_latency_budget():
    Gst = live_stream.Gst
    Gst.init(None)
    pipeline = Gst.parse_launch(
        live_stream.AUDIO_SOURCE + "! identity sleep-time=10000 ! fakesink sync=false async=false"
    )
    source = pipeline.get_by_name("asrc")
    source.set_property(
        "caps",
        Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=1,layout=interleaved"),
    )
    pipeline.set_state(Gst.State.PLAYING)
    try:
        for index in range(100):
            buffer = Gst.Buffer.new_wrapped(bytes(960 * 2))
            buffer.pts = index * 20_000_000
            buffer.duration = 20_000_000
            source.emit("push-buffer", buffer)
        assert source.get_property("current-level-time") <= 100_000_000
        assert source.get_property("current-level-bytes") <= 5 * 960 * 2
    finally:
        pipeline.set_state(Gst.State.NULL)


def test_talk_control_tracks_capture_until_release_and_drops_late_callbacks(monkeypatch):
    from halo_gtk import talk_button

    calls, states, callbacks = [], [], []

    class Control:
        _held_session = None
        _press_revision = 0
        release = talk_button.HoldToTalkButton.release

        def _get_session(self):
            return SimpleNamespace(
                start_talking=lambda **kwargs: callbacks.append(kwargs["on_state_changed"]),
                stop_talking=lambda: calls.append("stop"),
            )

        def is_sensitive(self):
            return True

        def _show_state(self, state):
            states.append(state)

    button = Control()
    messages = []
    monkeypatch.setattr(talk_button, "show_toast", lambda _, text: messages.append(text))
    for outcome in ("active", "failed"):
        talk_button.HoldToTalkButton._press(button)
        talk_button.HoldToTalkButton._press(button)
        callbacks[-1](outcome)
        button.release()
        callbacks[-1]("active")
    assert len(callbacks) == 2 and calls == ["stop", "stop"]
    assert states == ["starting", "active", "stopped", "starting", "stopped"]
    assert messages == ["Microphone off. Check your input device, then hold to retry."]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["released", "timeout", "revoked"])
async def test_blocking_input_start_cannot_stall_loop_or_revive_track(monkeypatch, outcome):
    import threading

    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def set_state(state):
        if state == ring_media.Gst.State.PLAYING:
            entered.set()
            release.wait(1)
        else:
            closed.set()

    pipeline = SimpleNamespace(get_by_name=lambda _: object(), set_state=set_state)
    monkeypatch.setattr(ring_media.Gst, "parse_launch", lambda _: pipeline)
    monkeypatch.setattr(ring_media, "MIC_START_TIMEOUT", 0.12)
    allowed = True
    track = ring_media.MicrophoneTrack(capture_allowed=lambda: allowed)
    task = asyncio.create_task(track.start_capture())
    try:
        assert await asyncio.to_thread(entered.wait, 0.5)
        assert not task.done()
        if outcome == "released":
            await track.stop_capture()
        if outcome == "revoked":
            allowed = False
        result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 0.5)
        assert isinstance(result[0], Exception)
        assert not track._active and not any(bytes((await track.recv()).planes[0]))
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await track.stop_capture()
    assert await asyncio.to_thread(closed.wait, 0.5)


def test_unmute_returns_before_blocked_output_and_mute_discards_late_start(monkeypatch):
    import threading

    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def set_state(state):
        if state == live_stream.Gst.State.PLAYING:
            entered.set()
            release.wait(1)
        else:
            closed.set()

    bus = SimpleNamespace(
        add_signal_watch=lambda: None,
        connect=lambda *_: 1,
        disconnect=lambda *_: None,
        remove_signal_watch=lambda: None,
    )
    pipeline = SimpleNamespace(
        get_by_name=lambda _: SimpleNamespace(set_property=lambda *_: None),
        set_state=set_state,
        get_bus=lambda: bus,
    )
    monkeypatch.setattr(live_stream.Gst, "parse_launch", lambda _: pipeline)
    monkeypatch.setattr(live_stream, "_audio_sink_description", lambda: "fakesink")
    timers = []
    monkeypatch.setattr(
        live_stream.GLib, "timeout_add", lambda delay, cb, *args: timers.append(lambda: cb(*args))
    )
    view = LiveStreamView.__new__(LiveStreamView)
    view._resources = SimpleNamespace(token=1)
    view._audio_pipeline = view._audio_appsrc = view._audio_watch = None
    view._privacy_current = lambda *_: True
    try:
        view.set_volume(0.5)
        assert entered.wait(0.5)
        assert view._audio_appsrc is None and timers
        view.set_volume(0)
    finally:
        release.set()
        view._stop_audio_output()
    assert closed.wait(0.5)
    assert not timers[0]() and view._audio_appsrc is None


def test_talk_reduces_playback_and_restores_the_latest_volume(monkeypatch):
    from tests.test_live_stream_lifecycle import FakeDevice, LoopClient, make_bare_view

    resources = _StreamResources(1, FakeDevice(), LoopClient(), "fixture")
    view = make_bare_view(resources)
    volumes = []
    view._audio_pipeline = object()
    view._vol_element = SimpleNamespace(set_property=lambda _, v: volumes.append(v))
    monkeypatch.setattr(live_stream.GLib, "idle_add", lambda callback: callback())
    view._submit = lambda _client, coro, _label: (coro.close(), True)[1]
    view.set_volume(0.8)
    view.start_talking()
    assert 0 < volumes[-1] < 0.8
    view.set_volume(0.4)
    assert 0 < volumes[-1] < 0.4
    view.stop_talking()
    assert volumes[-1] == 0.4
