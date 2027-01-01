from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from halo_gtk import recording_player
from halo_gtk.recording_player import Gst, RecordingPlayer
from halo_gtk.ring_client import RingClient
from halo_gtk.volume import VolumeMemory


def test_playback_unmute_restores_volume_on_first_click_after_slider_drag():
    view = RecordingPlayer.__new__(RecordingPlayer)
    view._player = Mock()
    view._mute_btn = Mock()
    view._vol_scale = Mock()

    def set_level(level):
        view._vol_scale.get_value.return_value = level

    view._vol_scale.set_value.side_effect = set_level
    view._volume_memory = VolumeMemory(view._vol_scale)
    view._vol_scale.get_value.return_value = 0.8
    view._on_volume_changed(view._vol_scale)
    gesture = Mock()
    gesture.get_widget.return_value = view._vol_scale
    view._volume_memory._pressed(gesture)
    for level in (0.6, 0.1, 0.08, 0.01, 0):
        view._vol_scale.set_value(level)
        view._on_volume_changed(view._vol_scale)
    view._volume_memory._released(gesture)
    view._mute_btn.set_tooltip_text.assert_called_with("Unmute")
    view._on_mute_clicked()
    view._mute_btn.set_tooltip_text.assert_called_with("Mute")
    view._player.set_property.assert_called_with("volume", 0.8)


def test_missing_gtk_sink_disables_pipeline(monkeypatch):
    view = RecordingPlayer.__new__(RecordingPlayer)
    monkeypatch.setattr(Gst.ElementFactory, "make", Mock(side_effect=[Mock(), None]))
    view._build_pipeline()
    assert view._player is None


def test_arrow_seek_scales_to_five_seconds(monkeypatch):
    view = RecordingPlayer.__new__(RecordingPlayer)
    view._player = Mock()
    view._player.query_duration.return_value = (True, 120 * Gst.SECOND)
    view._player.query.return_value = False
    view._scrubber = Mock()
    view._seek_id = 1
    monkeypatch.setattr(recording_player.Gst.Query, "new_seeking", Mock())
    view._on_duration_changed()
    assert view._scrubber.set_increments.call_args.args[0] == pytest.approx(5 / 120)


def test_buffering_pauses_then_resumes_only_if_user_did_not_pause():
    view = RecordingPlayer.__new__(RecordingPlayer)
    view._player = Mock()
    view._loaded_uri = "https://example.test/clip"
    view._ended = view._buffering = False
    view._wants_playback = True
    view._play_btn = Mock()
    view._stop_poll = Mock()
    message = Mock()
    message.parse_buffering.side_effect = [12, 100, 50, 100]
    view._on_buffering(None, message)
    view._player.set_state.assert_called_with(Gst.State.PAUSED)
    view._on_buffering(None, message)
    view._player.set_state.assert_called_with(Gst.State.PLAYING)
    view._on_buffering(None, message)
    view._on_play_pause()
    view._on_buffering(None, message)
    view._player.set_state.assert_called_with(Gst.State.PAUSED)


@pytest.mark.parametrize(
    "link",
    [
        "http://example.test/clip",
        "file:///tmp/other",
        "ftp://example.test",
        "https://name@example.test/x",
    ],
)
def test_remote_playback_rejects_invalid_urls(link):
    view = SimpleNamespace(load_uri=Mock(), _load_uri=Mock(), show_error=Mock())
    RecordingPlayer.load_url(view, link)
    view.show_error.assert_called_once()
    view.load_uri.assert_not_called()
    view._load_uri.assert_not_called()


def test_retiring_a_recording_cancels_inflight_request(monkeypatch):
    client = RingClient()
    cancel = Event()
    future = Future()

    def submit(coro):
        coro.close()
        cancel.set()
        return future

    monkeypatch.setattr(client, "recording_target_current", lambda *_: True)
    monkeypatch.setattr(client, "submit", submit)
    assert client.recording_url(object(), 9, 3, cancel) is None
    assert future.cancelled()
