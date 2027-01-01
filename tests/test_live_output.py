"""A local sound device can disappear without ending the camera session."""

from types import SimpleNamespace

import pytest

from halo_gtk.focused_live_page import FocusedLivePage
from halo_gtk.live_stream import GLib, Gst, LiveStreamView


def test_readiness_uses_frame_state_without_encoding():
    calls = []
    session = SimpleNamespace(
        device=object(),
        state="active",
        active=True,
        has_current_frame=lambda: True,
        get_paintable=lambda: SimpleNamespace(
            get_intrinsic_width=lambda: 640, get_intrinsic_height=lambda: 360
        ),
    )
    page = SimpleNamespace(
        _session=session,
        _device=session.device,
        _update_stream_controls=lambda: None,
        _show_session_paintable=lambda: calls.append("shown"),
        _live_ready_source_id=9,
    )
    assert not FocusedLivePage._promote_live_when_ready(page)
    assert page._live_ready_source_id is None and calls == ["shown"]


def test_audio_failure_ignores_retired_outputs_and_leaves_video_intact():
    bus = object()
    sound = object()
    resources = object()
    video = object()
    view = SimpleNamespace(
        _stream_token=7,
        _audio_appsrc=sound,
        _resources=resources,
        _pipeline=video,
        _audio_watch=(bus, 42),
    )
    stopped = []
    view._audio_unavailable = lambda: stopped.append(sound)
    message = SimpleNamespace(parse_error=lambda: ("Device disappeared", ""))
    LiveStreamView._on_audio_error(view, bus, message, 6)
    LiveStreamView._on_audio_error(view, object(), message, 7)
    LiveStreamView._audio_push_failed(view, 7, object())
    assert not stopped
    LiveStreamView._on_audio_error(view, bus, message, 7)
    assert stopped == [sound]
    assert view._pipeline is video and view._resources is resources


@pytest.mark.parametrize("kind", ["video", "audio", "warning"])
def test_bus_diagnostics_log_only_domain_code_and_element(kind, caplog):
    Gst.init(None)
    source = Gst.ElementFactory.make("fakesink", "test-sink")
    error = GLib.Error.new_literal(
        Gst.StreamError.quark(), "Private message", Gst.StreamError.DECODE
    )
    create = Gst.Message.new_warning if kind == "warning" else Gst.Message.new_error
    message = create(source, error, "Private debug info")
    bus = object()
    view = SimpleNamespace(
        _stream_token=1, _audio_watch=(bus, 42), _audio_unavailable=lambda: None, _resources=None
    )

    if kind == "audio":
        LiveStreamView._on_audio_error(view, bus, message, 1)
    else:
        LiveStreamView._on_gst_message(view, bus, message)

    assert f"domain={error.domain} code={int(error.code)} element=test-sink" in caplog.text
    assert "Private" not in caplog.text


def test_bus_diagnostics_handle_missing_source_without_logging_debug(caplog):
    error = SimpleNamespace(domain="gst-resource-error-quark", code=3)
    message = SimpleNamespace(
        type=Gst.MessageType.ERROR, src=None, parse_error=lambda: (error, "Private")
    )
    LiveStreamView._on_gst_message(SimpleNamespace(_resources=None), None, message)
    assert "domain=gst-resource-error-quark code=3 element=unknown" in caplog.text
    assert "Private" not in caplog.text
