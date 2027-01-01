"""Tests for camera page ordering helpers."""

import io
import threading
from types import SimpleNamespace

import pytest
from PIL import Image
from ring_doorbell.const import PUSH_ACTION_DING

from halo_gtk import camera_tile
from halo_gtk.camera_privacy import CameraPreview
from halo_gtk.cameras_page import (
    CamerasPage,
    CameraTile,
    _apply_preview_blur,
    _density_columns,
    _preview_blur_radius,
    _reorder_ids,
)
from tests.privacy_helpers import grant_current


class _FakeToggle:
    def __init__(self, active=False):
        self.active = active

    def get_active(self):
        return self.active

    def set_active(self, active):
        self.active = active

    def handler_block_by_func(self, _callback):
        pass

    def handler_unblock_by_func(self, _callback):
        pass


def test_density_columns_follow_shared_preset(monkeypatch):
    from halo_gtk import config

    monkeypatch.setattr(config, "load", lambda: {"camera_grid_density_preset": "balanced"})
    assert [_density_columns(mode) for mode in ("small", "medium", "large")] == [4, 2, 1]

    monkeypatch.setattr(config, "load", lambda: {"camera_grid_density_preset": "dense"})
    assert [_density_columns(mode) for mode in ("small", "medium", "large")] == [5, 3, 2]


def test_dense_large_uses_fixed_ratio_for_two_column_grid(monkeypatch):
    from halo_gtk import config

    ratios = []
    details = []
    tile = SimpleNamespace(
        _size_mode="medium",
        _native_h=3,
        _native_w=4,
        _live_monitoring=False,
        aspect_box=SimpleNamespace(set_ratio=ratios.append),
        _details_grid=SimpleNamespace(set_visible=details.append),
    )
    monkeypatch.setattr(config, "load", lambda: {"camera_grid_density_preset": "dense"})

    CameraTile.update_ratio(tile, "large")

    assert ratios == [9 / 16]
    assert details == [True]


def test_wrapping_medium_tiles_retain_controls_at_narrow_width(monkeypatch):
    from halo_gtk import config

    compact_states = []
    page = CamerasPage.__new__(CamerasPage)
    page._size_mode = "medium"
    page._cards = {1: SimpleNamespace(set_compact_presentation=compact_states.append)}
    monkeypatch.setattr(config, "load", lambda: {"camera_grid_density_preset": "dense"})

    page._update_tile_compactness(344)
    page._update_tile_compactness(1000)

    assert compact_states == [False, False]


def test_embedded_camera_selection_preserves_full_device_list_and_order(monkeypatch):
    from halo_gtk import config

    devices = [SimpleNamespace(id=device_id) for device_id in (4, 1, 6, 2, 3)]
    page = CamerasPage.__new__(CamerasPage)
    page._embedded = True
    page._show_monitoring_controls = False
    page._order = [device.id for device in devices]
    saved = []
    monkeypatch.setattr(config, "save", saved.append)

    assert page._visible_devices(devices) == devices[:3]
    page._save_camera_order()

    assert [device.id for device in devices] == [4, 1, 6, 2, 3]
    assert page._order == [4, 1, 6, 2, 3]
    assert saved == []


def test_failed_preview_decode_does_not_reset_age():
    timer_changes = []
    tile = SimpleNamespace(
        device=SimpleNamespace(name="Camera"),
        _show_snapshot_timer=True,
        _snapshot_loaded_at=100.0,
        _timer_label=SimpleNamespace(set_visible=timer_changes.append),
        _update_timer=lambda: timer_changes.append("updated"),
    )

    CameraTile.set_snapshot(tile, b"invalid image")

    assert tile._snapshot_loaded_at == 100.0
    assert timer_changes == []


def test_preview_age_describes_local_load_time(monkeypatch):
    from halo_gtk import cameras_page

    labels = []
    tile = SimpleNamespace(
        _live_monitoring=False,
        _snapshot_loaded_at=100.0,
        _timer_label=SimpleNamespace(get_visible=lambda: True, set_label=labels.append),
    )
    monkeypatch.setattr(cameras_page.camera_privacy, "privacy_time", lambda: 170.0)

    CameraTile._update_timer(tile)

    assert labels == ["70s"]


def test_camera_tile_keyboard_activation_selects_camera():
    activated = []
    device = SimpleNamespace(id=7)
    tile = SimpleNamespace(
        device=device,
        _is_layout_editing=lambda: False,
        _on_activate=activated.append,
    )

    assert CameraTile._on_key_pressed(tile, None, 0xFF0D, 0, None) is True
    assert activated == [device]


def test_camera_tile_stops_active_talkback_before_releasing_owner():
    calls = []
    tile = SimpleNamespace(_mic_btn=SimpleNamespace(release=lambda: calls.append("stop")))
    CameraTile.stop_talking(tile)
    assert calls == ["stop"]


def test_camera_tile_reports_immediate_stream_start_failure(monkeypatch):

    class FailedManager:
        def acquire(self, *_args, **_kwargs):
            raise RuntimeError("failed")

    states = []
    tile = SimpleNamespace(
        _live_monitoring=True,
        _live_active=False,
        _stream_start_failed=False,
        _set_volume_state=lambda _volume: None,
        _set_stream_state=lambda *args: states.append(args),
        device=SimpleNamespace(id=7, name="Camera"),
    )
    monkeypatch.setattr(camera_tile, "get_live_session_manager", FailedManager)
    grant_current(monkeypatch, tile.device)

    started = CameraTile.start_live_monitoring(tile)

    assert started is False
    assert tile._stream_start_failed is True
    assert states == [("Stream failed", "dialog-error-symbolic", "offline")]


def test_async_stream_failure_clears_tile_active_state_for_retry(monkeypatch):

    session = SimpleNamespace(active=False, owners={"live-monitoring"})
    manager = SimpleNamespace(session_for=lambda _device_id: session)
    states = []
    sensitivity = []
    tile = SimpleNamespace(
        device=SimpleNamespace(id=7),
        _live_active=True,
        _stream_start_failed=False,
        stop_talking=lambda: states.append(("stop-talking",)),
        _set_stream_controls_sensitive=sensitivity.append,
        _set_stream_state=lambda *args: states.append(args),
    )
    monkeypatch.setattr(camera_tile, "get_live_session_manager", lambda: manager)

    session.device = tile.device
    CameraTile._refresh_stream_state(tile)

    assert tile._live_active is False
    assert sensitivity == [False]
    assert states == [
        ("stop-talking",),
        ("Stream unavailable", "dialog-error-symbolic", "offline"),
    ]


def test_opening_focused_view_stops_grid_talkback(monkeypatch):
    from halo_gtk import cameras_page

    calls = []
    device = SimpleNamespace(id=7)
    page = CamerasPage.__new__(CamerasPage)
    page._cards = {7: SimpleNamespace(stop_talking=lambda: calls.append("stop-talking"))}
    page._show_monitoring_controls = True
    page._stop_monitoring_streams_except = lambda device_id: calls.append(("keep", device_id))
    page._update_monitoring_buttons = lambda: None
    page._on_open_live_focus = lambda *args: calls.append(("focus", args))
    page._snapshot_cache = {}
    monkeypatch.setattr(
        cameras_page._cfg,
        "load",
        lambda: {"live_monitoring_keep_streams_in_focus": True},
    )

    page._show_live(device)

    assert calls[0] == "stop-talking"
    assert calls[1][0] == "focus"


def test_siren_confirmation_rejects_a_replaced_camera_or_client(monkeypatch):
    from halo_gtk import cameras_page

    client = object()
    device = SimpleNamespace(id=7)
    sent = []
    page = SimpleNamespace(
        _cards={7: SimpleNamespace(device=device)},
        _set_siren=lambda *args, **kwargs: sent.append((args, kwargs)),
    )
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)

    CamerasPage._on_siren_confirmed(page, None, "activate", device, client)
    page._cards[7] = SimpleNamespace(device=SimpleNamespace(id=7))
    CamerasPage._on_siren_confirmed(page, None, "activate", device, client)
    page._cards[7] = SimpleNamespace(device=device)
    monkeypatch.setattr(cameras_page, "get_client", object)
    CamerasPage._on_siren_confirmed(page, None, "activate", device, client)

    assert sent == [((device, 30), {"client": client})]


def test_refresh_keeps_saved_layouts_that_match_a_partial_inventory(tmp_path, monkeypatch):
    from halo_gtk import live_layouts

    path = tmp_path / "live-monitoring-layouts.json"
    monkeypatch.setattr(live_layouts, "LAYOUTS_FILE", path)
    live_layouts.save_layouts(
        [{"id": "patio", "name": "Patio", "order": [1, 2], "visible": [1, 2]}]
    )
    saved_text = path.read_text(encoding="utf-8")
    page = SimpleNamespace(
        _show_monitoring_controls=True,
        _devices=[SimpleNamespace(id=1)],
        _layout_is_default_equivalent=lambda _layout: True,
        _is_default_live_layout=lambda: True,
        _layout_name=SimpleNamespace(set_label=lambda _label: None),
        _save_layout_btn=SimpleNamespace(set_sensitive=lambda _value: None),
        _rename_layout_btn=SimpleNamespace(set_visible=lambda _value: None),
        _delete_layout_btn=SimpleNamespace(set_visible=lambda _value: None),
        _rebuild_live_layout_menu=lambda: None,
    )

    CamerasPage._refresh_live_layout_state(page)

    assert page._layout_records == []
    assert path.read_text(encoding="utf-8") == saved_text


def test_saved_layout_restores_live_selection_without_discarding_missing_members(monkeypatch):
    from halo_gtk import live_layouts

    page = CamerasPage.__new__(CamerasPage)
    page._devices = [
        SimpleNamespace(id=identity, name=f"Camera {identity}") for identity in (1, 2, 3)
    ]
    page._order = [1, 2, 3]
    page._live_camera_ids = None
    page._legacy_hidden_ids = set()
    page._layout_popover = SimpleNamespace(popdown=lambda: None)
    page._set_size_button_state = lambda: None
    page._persist_live_monitoring_state = lambda: True
    populated = []
    page._populate_devices = populated.append
    monkeypatch.setattr(
        live_layouts,
        "load_layouts",
        lambda: [{"id": "patio", "size": "small", "order": [3, 2, 99], "visible": [3, 99]}],
    )

    page._on_select_saved_live_layout(None, "patio")

    assert page._current_live_camera_ids() == [3]
    assert page._current_live_layout_payload() == ("small", [3, 2, 99, 1], [3, 99])
    assert populated == [page._devices]


def test_hiding_inspector_stops_selected_camera_talkback():
    calls = []
    toggle = _FakeToggle(active=True)
    page = SimpleNamespace(
        _selected_tile=lambda: SimpleNamespace(stop_talking=lambda: calls.append("stop")),
        _inspector_toggle=toggle,
    )
    split = SimpleNamespace(get_show_sidebar=lambda: False)

    CamerasPage._sync_inspector_toggle(page, split, None)

    assert calls == ["stop"]
    assert toggle.active is False


def test_reorder_ids_moves_source_before_destination():
    assert _reorder_ids([1, 2, 3], {1, 2, 3}, 3, 1) == [3, 1, 2]


def test_reorder_ids_ignores_missing_source_or_destination():
    assert _reorder_ids([1, 2, 3], {1, 2, 3}, 4, 1) == [1, 2, 3]
    assert _reorder_ids([1, 2, 3], {1, 2, 3}, 3, 4) == [1, 2, 3]


def test_reorder_ids_filters_unavailable_devices():
    assert _reorder_ids([1, 2, 3, 4], {1, 3, 4}, 4, 1) == [4, 1, 3]


def test_preview_blur_returns_valid_png():
    image = Image.new("RGB", (64, 36), color=(200, 20, 20))
    buf = io.BytesIO()
    image.save(buf, format="PNG")

    blurred = _apply_preview_blur(buf.getvalue())

    with Image.open(io.BytesIO(blurred)) as result:
        assert result.size == (64, 36)
        assert result.format == "PNG"


def test_preview_blur_radius_scales_with_snapshot_size():
    assert _preview_blur_radius(640, 360) == 9.0
    assert _preview_blur_radius(1280, 720) == 18.0


def test_blur_failure_does_not_return_the_original_for_a_disabled_camera():
    assert _apply_preview_blur(b"unreadable preview") is None


def test_live_monitoring_start_requires_selection_within_max():
    page = CamerasPage.__new__(CamerasPage)
    page._show_monitoring_controls = True
    page._cards = dict.fromkeys([1, 2, 3, 4, 5])
    page._current_live_camera_ids = lambda: [1, 2, 3, 4, 5]
    page._max_live_monitoring_streams = lambda: 4

    assert page._can_start_live_monitoring() is False

    page._current_live_camera_ids = lambda: [1, 2, 3, 4]
    assert page._can_start_live_monitoring() is True

    page._current_live_camera_ids = lambda: []
    assert page._can_start_live_monitoring() is False


def test_default_view_includes_cameras_added_beyond_the_stream_limit():
    page = CamerasPage.__new__(CamerasPage)
    page._embedded = False
    page._devices = [
        SimpleNamespace(id=identity, name=f"Camera {identity}") for identity in range(1, 7)
    ]
    page._order = []
    page._live_camera_ids = None
    page._legacy_hidden_ids = set()
    page._max_live_monitoring_streams = lambda: 4

    assert page._visible_devices(page._devices) == page._devices
    assert page._current_live_camera_ids() == [1, 2, 3, 4]


def test_live_monitoring_stream_gate_denies_above_max(monkeypatch):
    from halo_gtk import cameras_page

    class FakeManager:
        def __init__(self):
            self.sessions = {
                device_id: SimpleNamespace(active=True, owners={"live-monitoring"})
                for device_id in [1, 2, 3, 4]
            }

        def session_for(self, device_id):
            return self.sessions.get(device_id)

        def reservation_count(self):
            return 4

    page = CamerasPage.__new__(CamerasPage)
    page._active_monitoring_stream_ids = {1, 2, 3, 4}
    page._cards = {device_id: object() for device_id in [1, 2, 3, 4, 5]}
    page._max_live_monitoring_streams = lambda: 4
    monkeypatch.setattr(cameras_page, "get_live_session_manager", FakeManager)

    assert page._reserve_live_monitoring_stream(2) is True
    assert page._reserve_live_monitoring_stream(5) is False


def test_live_monitoring_stream_gate_drops_failed_manager_session(monkeypatch):
    from halo_gtk import cameras_page

    class FakeManager:
        def __init__(self):
            self.sessions = {
                1: SimpleNamespace(active=False, owners={"live-monitoring"}),
                2: SimpleNamespace(active=True, owners={"live-monitoring"}),
            }

        def session_for(self, device_id):
            return self.sessions.get(device_id)

        def reservation_count(self):
            return sum(session.active for session in self.sessions.values())

    page = CamerasPage.__new__(CamerasPage)
    page._active_monitoring_stream_ids = {1, 2}
    page._cards = {device_id: object() for device_id in [1, 2, 3]}
    page._max_live_monitoring_streams = lambda: 2
    monkeypatch.setattr(cameras_page, "get_live_session_manager", FakeManager)

    assert page._reserve_live_monitoring_stream(3) is True
    assert page._active_monitoring_stream_ids == {2, 3}


def test_live_monitoring_start_volume_follows_config(monkeypatch):
    from halo_gtk import config

    page = CamerasPage.__new__(CamerasPage)

    monkeypatch.setattr(config, "load", lambda: {"live_monitoring_unmute_on_start": False})
    assert page._live_monitoring_start_volume() == 0.0

    monkeypatch.setattr(config, "load", lambda: {"live_monitoring_unmute_on_start": True})
    assert page._live_monitoring_start_volume() == 1.0


@pytest.mark.parametrize("monitoring", [False, True])
def test_event_refresh_keeps_the_preview_sharp(monkeypatch, monitoring):
    from halo_gtk import cameras_page

    class FakeClient:
        def __init__(self):
            self.event_preview_calls = 0
            self.snapshot_calls = 0

        def event_preview_for_device(self, _device, _event):
            self.event_preview_calls += 1
            return b"event-preview"

        def snapshot_for_device(self, _device):
            self.snapshot_calls += 1
            return b"snapshot"

    client = FakeClient()
    page = CamerasPage.__new__(CamerasPage)
    page._show_monitoring_controls = monitoring
    captured = {}
    page._set_card_snapshot = lambda device_id, preview, generation=None, obscured=None: (
        captured.update({"device_id": device_id, "data": preview.data, "obscured": obscured})
    )
    monkeypatch.setattr(cameras_page, "_apply_preview_blur", lambda _: b"blurred derivative")
    device = SimpleNamespace(id=12, name="Front Door", motion_detection=True)
    event = SimpleNamespace(id=34)
    grant_current(monkeypatch, device, client)

    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page.GLib, "idle_add", lambda callback, *args: callback(*args))

    page._load_snapshot(device, event)

    assert client.event_preview_calls == 1
    assert client.snapshot_calls == 0
    assert captured == {
        "device_id": 12,
        "data": b"event-preview",
        "obscured": b"blurred derivative" if monitoring else None,
    }


def test_stale_snapshot_generation_does_not_update_cache(monkeypatch):
    page = CamerasPage.__new__(CamerasPage)
    page._snapshot_generation = 2
    page._snapshot_cache = {}
    page._cards = {}
    lease = grant_current(monkeypatch, SimpleNamespace(id=12))

    page._set_card_snapshot(12, CameraPreview(b"old", lease), generation=1)
    assert page._snapshot_cache == {}

    preview = CameraPreview(b"new", lease)
    page._set_card_snapshot(12, preview, generation=2)
    assert page._snapshot_cache == {12: preview}


def test_stale_snapshot_finish_does_not_clear_current_inflight():
    page = CamerasPage.__new__(CamerasPage)
    page._snapshot_generation = 2
    page._snapshot_inflight_generations = {12: 2}
    page._snapshot_pending_events = {}
    page._snapshot_restart_timer_ids = set()

    page._finish_snapshot_load(12, generation=1)

    assert page._snapshot_inflight_generations == {12: 2}


def test_stale_camera_fetch_error_is_ignored():
    page = CamerasPage.__new__(CamerasPage)
    page._devices_request_generation = 2

    assert page._show_fetch_error("stale", generation=1) is False


def test_snapshot_updates_switch_event_client_without_duplicate_subscription():
    class FakeClient:
        def __init__(self):
            self.added = []
            self.removed = []

        def add_event_callback(self, callback):
            self.added.append(callback)

        def remove_event_callback(self, callback):
            self.removed.append(callback)

    page = CamerasPage.__new__(CamerasPage)
    page._snapshot_updates_active = False
    page._event_client = None
    first = FakeClient()
    second = FakeClient()

    page._activate_snapshot_updates(first)
    page._activate_snapshot_updates(first)
    page._activate_snapshot_updates(second)

    assert first.added == [page._on_ring_event]
    assert first.removed == [page._on_ring_event]
    assert second.added == [page._on_ring_event]
    assert page._event_client is second
    assert page._snapshot_updates_active is True


def test_deactivate_snapshot_updates_cancels_hidden_page_work(monkeypatch):
    from halo_gtk import cameras_page

    class FakeClient:
        def __init__(self):
            self.removed = []

        def remove_event_callback(self, callback):
            self.removed.append(callback)

    client = FakeClient()
    page = CamerasPage.__new__(CamerasPage)
    page._waiting_for_privacy = {}
    page._snapshot_updates_active = True
    page._event_client = client
    page._devices_request_generation = 3
    page._snapshot_generation = 7
    cancelled = page._snapshot_cancel_event = threading.Event()
    page._refresh_timers = {1: 41, 2: 42}
    page._snapshot_inflight_generations = {1: 7}
    page._snapshot_pending_events = {1: object()}
    page._snapshot_restart_timer_ids = {1}
    removed_sources = []
    monkeypatch.setattr(cameras_page.GLib, "source_remove", removed_sources.append)

    page.deactivate_snapshot_updates()

    assert client.removed == [page._on_ring_event]
    assert removed_sources == [41, 42]
    assert page._event_client is None
    assert page._snapshot_updates_active is False
    assert page._devices_request_generation == 4
    assert page._snapshot_generation == 8
    assert cancelled.is_set() and not page._snapshot_cancel_event.is_set()
    assert page._refresh_timers == {}
    assert page._snapshot_inflight_generations == {}
    assert page._snapshot_pending_events == {}
    assert page._snapshot_restart_timer_ids == set()


def test_cancelled_preview_does_not_start_fallback_or_update_a_card(monkeypatch):
    from halo_gtk import cameras_page

    cancelled = threading.Event()
    calls = []

    def snapshot(_device, *, cancel_event):
        assert cancel_event is cancelled
        calls.append("snapshot")
        cancel_event.set()
        return None

    client = SimpleNamespace(
        snapshot_for_device=snapshot,
        last_event_frame_for_device=lambda *_args, **_kwargs: calls.append("fallback"),
    )
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage.__new__(CamerasPage)
    page._show_monitoring_controls = True
    page._set_card_snapshot = lambda *_args: calls.append("update")
    device = SimpleNamespace(id=1, name="fixture")
    grant_current(monkeypatch, device, client)
    page._load_snapshot(device, cancel_event=cancelled)
    assert calls == ["snapshot"]


def test_legacy_doorbell_push_refreshes_matching_camera_snapshot():
    device = SimpleNamespace(id=12, name="Front Door")
    page = CamerasPage.__new__(CamerasPage)
    page._snapshot_updates_active = True
    page._cards = {12: SimpleNamespace(device=device)}
    cancelled = []
    queued = []
    page._cancel_refresh_timer = cancelled.append
    page._queue_snapshot_load = lambda queued_device, event, **kwargs: queued.append(
        (queued_device, event, kwargs)
    )
    event = SimpleNamespace(kind=PUSH_ACTION_DING, doorbot_id="12")

    page._on_ring_event(event)

    assert cancelled == [12]
    assert queued == [(device, event, {"restart_timer": True})]


def test_leaving_monitoring_stops_talkback_even_when_video_continues(monkeypatch):
    from halo_gtk import cameras_page

    calls = []
    page = CamerasPage.__new__(CamerasPage)
    page._cards = {
        1: SimpleNamespace(stop_talking=lambda: calls.append("stop-talking")),
    }
    page._show_monitoring_controls = True
    page.deactivate_snapshot_updates = lambda: calls.append("deactivate-snapshots")
    page.stop_live_monitoring = lambda: calls.append("stop-video")
    monkeypatch.setattr(
        cameras_page._cfg,
        "load",
        lambda: {"live_monitoring_continue_on_page_exit": True},
    )

    page.on_page_hidden()

    assert calls == ["deactivate-snapshots", "stop-talking"]


def test_camera_layout_arrow_keys_move_focused_camera_one_visible_position():
    from gi.repository import Gdk

    from halo_gtk.cameras_page import CamerasPage

    moved, focused = [], []
    device = SimpleNamespace(id=7)
    tile = SimpleNamespace(device=device, _is_layout_editing=lambda: True)
    page = SimpleNamespace(
        _order=[1, 3, 7, 9],
        _cards={1: object(), 7: SimpleNamespace(grab_focus=lambda: focused.append(7)), 9: object()},
        _on_reorder=lambda src, dst: moved.append((src, dst)),
    )
    tile._move_by = lambda identity, offset: CamerasPage._move_camera_by(page, identity, offset)
    assert CameraTile._on_key_pressed(tile, None, Gdk.KEY_Left, 0, 0)
    assert CameraTile._on_key_pressed(tile, None, Gdk.KEY_Right, 0, 0)
    assert moved == [(7, 1), (7, 9)] and focused == [7, 7]


def test_obscured_preview_is_downsampled_before_blur_and_suppresses_detail():
    image = Image.new("RGB", (1280, 720), color="white")
    for x in range(0, image.width, 8):
        image.paste("black", (x, 0, x + 4, image.height))
    data = io.BytesIO()
    image.save(data, "PNG")
    with Image.open(io.BytesIO(_apply_preview_blur(data.getvalue()))) as fallback:
        assert fallback.size == (320, 180)
        low, high = fallback.crop((16, 0, 304, 180)).convert("L").getextrema()
        assert high - low < 10
        assert high <= 110


@pytest.mark.parametrize("origin", ["cache", "history"])
def test_repeated_fallback_retains_receipt_time(monkeypatch, origin):
    page = CamerasPage.__new__(CamerasPage)
    page._snapshot_cache = {}
    page._cards = {}
    lease = grant_current(monkeypatch, SimpleNamespace(id=12))
    page._set_card_snapshot(12, CameraPreview(b"same", lease, 70.0))
    page._set_card_snapshot(12, CameraPreview(b"same", lease, 140.0, origin))
    assert page._snapshot_cache[12].received_at == 70.0
    assert page._snapshot_cache[12].origin == origin
    page._set_card_snapshot(12, CameraPreview(b"different", lease, 155.0, origin))
    assert page._snapshot_cache[12].received_at == 155.0


def test_old_camera_tile_cannot_detach_or_display_same_id_replacement(monkeypatch):
    from unittest.mock import Mock

    tile = Mock(_live_monitoring=True, device=SimpleNamespace(id=1))
    session = Mock(device=SimpleNamespace(id=1))
    manager = Mock()
    manager.session_for.return_value = session
    monkeypatch.setattr(camera_tile, "get_live_session_manager", lambda: manager)
    CameraTile.attach_existing_live_session(tile)
    CameraTile.stop_live_monitoring(tile)
    session.attach_to.assert_not_called()
    manager.release.assert_not_called()
    assert tile.mark_live_monitoring_stopped.call_count == 2


def test_dragging_writes_only_on_save_and_failed_save_restores_wall(monkeypatch):
    from halo_gtk import cameras_page

    page = CamerasPage.__new__(CamerasPage)
    page._show_monitoring_controls = True
    page._devices = [SimpleNamespace(id=i, name=str(i)) for i in [1, 2, 3]]
    page._cards = {device.id: device for device in page._devices}
    page._order = [1, 2, 3]
    page._camera_order_config_key = "live_monitoring_camera_order"
    page._grid_size_config_key = "live_monitoring_grid_size"
    page._set_size_button_state = page._rebuild_grid = page._refresh_live_layout_state = lambda: (
        None
    )
    page._rebuild_live_camera_selection = lambda *_: None
    writes, errors = [], []

    def denied(cfg):
        writes.append(cfg)
        raise PermissionError("read only")

    monkeypatch.setattr(
        cameras_page._cfg, "load", lambda: {"live_monitoring_camera_order": [1, 2, 3]}
    )
    monkeypatch.setattr(cameras_page._cfg, "save", denied)
    monkeypatch.setattr(cameras_page, "show_toast", lambda _, message: errors.append(message))
    page._on_reorder(3, 1)
    page._on_reorder(2, 1)
    assert not writes and page._order == [3, 2, 1]
    page._save_camera_order()
    assert page._order == [1, 2, 3] and len(writes) == 1
    assert len(errors) == 1 and "Could not save" in errors[0]


def test_removed_camera_name_cannot_hide_command_error(monkeypatch):
    from unittest.mock import Mock

    from halo_gtk import cameras_page

    class Removed:
        id = 4

        @property
        def name(self):
            raise KeyError("removed")

    display = Mock()
    monkeypatch.setattr(cameras_page.Adw, "AlertDialog", display)
    CamerasPage._present_device_command_error(
        SimpleNamespace(get_root=lambda: None),
        "Could not update",
        Removed(),
        RuntimeError("offline"),
    )
    assert "offline" in display.call_args.kwargs["body"]


def test_return_from_focus_restarts_cancelled_first_inventory_only(monkeypatch):
    from halo_gtk import cameras_page

    client = SimpleNamespace(is_authenticated=True, _published_generation=3)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    calls = []
    page = SimpleNamespace(
        _inventory_bound=False,
        _preference_generation=3,
        _cards={},
        refresh=lambda: calls.append("refresh"),
        _activate_snapshot_updates=lambda owner: calls.append(owner),
        _refresh_monitoring_inspector=lambda: None,
        _update_monitoring_buttons=lambda: None,
    )
    CamerasPage.resume_after_focused(page)
    page._inventory_bound = True
    CamerasPage.resume_after_focused(page)
    client._published_generation = 4
    CamerasPage.resume_after_focused(page)
    assert calls == ["refresh", client, "refresh"]


@pytest.mark.parametrize(
    ("attrs", "seconds"),
    [
        ({"battery_present": True}, 300),
        ({"settings": {"power_mode": "wired"}}, 30),
        ({"battery_present": True, "health": {"ac_power": True}}, 30),
    ],
)
def test_fallback_uses_longer_interval_for_battery(monkeypatch, attrs, seconds):
    from halo_gtk import cameras_page

    delays = []
    monkeypatch.setattr(
        cameras_page.GLib, "timeout_add_seconds", lambda delay, *_: delays.append(delay)
    )
    page = CamerasPage.__new__(CamerasPage)
    page._cards = {1: SimpleNamespace(device=SimpleNamespace(_attrs=attrs))}
    page._snapshot_updates_active = True
    page._refresh_timers = {}
    page._start_refresh_timer(1)
    assert delays == [seconds]


@pytest.mark.parametrize(("mapped", "minimized"), [(False, False), (True, True)])
def test_hidden_snapshot_refresh_defers_without_request(monkeypatch, mapped, minimized):
    from gi.repository import Gdk

    from halo_gtk import cameras_page

    delays = []
    monkeypatch.setattr(
        cameras_page.GLib, "timeout_add_seconds", lambda delay, *_: delays.append(delay)
    )
    dev = SimpleNamespace(id=1)
    grant_current(monkeypatch, dev)
    page = CamerasPage.__new__(CamerasPage)
    page.get_mapped = lambda: mapped
    surface = SimpleNamespace(get_state=lambda: Gdk.ToplevelState.MINIMIZED if minimized else 0)
    page.get_root = lambda: SimpleNamespace(get_surface=lambda: surface)
    page._cards = {1: SimpleNamespace(device=dev)}
    page._snapshot_updates_active = True
    page._refresh_timers = {}
    page._snapshot_inflight_generations = {}
    page._snapshot_restart_timer_ids = set()
    page._snapshot_generation = 1
    starts = []
    monkeypatch.setattr(
        cameras_page.threading,
        "Thread",
        lambda **kw: SimpleNamespace(start=lambda: starts.append(True)),
    )
    page._queue_snapshot_load(dev, restart_timer=True)
    assert not starts and delays
    mapped = True
    minimized = False
    dev.name = "Camera"
    page._fallback_refresh(1)
    assert starts == [True]


def test_preview_respects_suspended_state_only_when_supported(monkeypatch):
    from halo_gtk import cameras_page

    flags = SimpleNamespace(MINIMIZED=1)
    monkeypatch.setattr(cameras_page, "Gdk", SimpleNamespace(ToplevelState=flags))
    state = 2 | 4
    surface = SimpleNamespace(get_state=lambda: state)
    page = CamerasPage.__new__(CamerasPage)
    page.get_mapped = lambda: True
    page.get_root = lambda: SimpleNamespace(get_surface=lambda: surface)

    # Older GDK has no SUSPENDED flag. Unrelated state bits must not pause previews.
    assert page._preview_visible()
    flags.SUSPENDED = 2
    assert not page._preview_visible()
    state &= ~flags.SUSPENDED
    assert page._preview_visible()
