from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from halo_gtk.display_time import clock_label
from halo_gtk.history_page import (
    HistoryPage,
    _devices_with_history_events,
    _event_datetime_label,
    _event_list_time_parts,
    _event_matches_device,
    _event_sort_key,
    _history_filter_devices,
    _merge_favorite_events,
    _VideoPlayer,
)
from halo_gtk.timeline import TimelineModel


class _Device:
    def __init__(self, name: str, family: str = "other"):
        self.name = name
        self.family = family


def test_event_list_time_parts_uses_today_and_yesterday_labels():
    now = datetime.now().astimezone().replace(hour=22, minute=5, second=0, microsecond=0)
    yesterday = now - timedelta(days=1)

    assert _event_list_time_parts(now) == ("Today", clock_label(now))
    assert _event_list_time_parts(yesterday) == ("Yesterday", clock_label(yesterday))


def test_event_list_time_parts_uses_weekday_month_day_for_older_events():
    old_event = datetime.now().astimezone().replace(
        hour=9,
        minute=23,
        second=0,
        microsecond=0,
    ) - timedelta(days=3)

    date_label, time_label = _event_list_time_parts(old_event)

    assert date_label not in {"Today", "Yesterday"}
    assert "," in date_label
    assert time_label == clock_label(old_event)


def test_event_sort_key_handles_aware_naive_missing_and_malformed_timestamps():
    events = [
        {"id": "missing"},
        {"id": "aware", "created_at": datetime(2026, 7, 25, 12, tzinfo=UTC)},
        {"id": "malformed", "created_at": "not-a-date"},
        {"id": "naive", "created_at": datetime(2026, 7, 25, 13)},
        {"id": "iso", "created_at": "2026-07-25T14:00:00+00:00"},
    ]

    events.sort(key=_event_sort_key, reverse=True)

    assert [event["id"] for event in events] == [
        "iso",
        "naive",
        "aware",
        "missing",
        "malformed",
    ]
    assert all(_event_sort_key(event).tzinfo is UTC for event in events)


def test_event_labels_ignore_malformed_timestamps():
    assert _event_datetime_label("not-a-date") == ""
    assert _event_list_time_parts("not-a-date") == ("", "")


def test_timeline_headers_group_local_dates_without_creating_event_rows(monkeypatch):
    from halo_gtk import history_page

    monkeypatch.setattr(history_page.Gtk, "Label", lambda **kwargs: kwargs)
    today = datetime.now().astimezone().replace(hour=12)

    def row(value):
        result = SimpleNamespace(_event_data={"created_at": value}, header=None)
        result.set_header = lambda header: setattr(result, "header", header)
        return result

    first = row(today)
    same_day = row(today - timedelta(minutes=5))
    yesterday = row(today - timedelta(days=1))
    unknown = row("invalid")
    for current, previous in (
        (first, None),
        (same_day, first),
        (yesterday, same_day),
        (unknown, yesterday),
    ):
        current.header = HistoryPage._event_date_header(current, previous)

    assert first.header["label"] == "Today"
    assert same_day.header is None
    assert yesterday.header["label"] == "Yesterday"
    assert unknown.header["label"] == "Date unavailable"
    assert all(item._event_data for item in (first, same_day, yesterday, unknown))


def test_timeline_load_more_row_has_no_date_header():
    assert HistoryPage._event_date_header(SimpleNamespace(), None) is None


def test_devices_with_history_events_filters_devices_without_events():
    camera = _Device("Doorbell Camera")
    chime = _Device("Master Bathroom Chime Pro")
    floodlight = _Device("Front Yard Floodlight Cam")

    devices = _devices_with_history_events(
        [camera, chime, floodlight],
        [{"id": 1, "_device": camera}, {"id": 2, "_device": floodlight}],
    )

    assert devices == [camera, floodlight]


def test_history_filter_devices_keeps_camera_devices_and_excludes_chimes():
    doorbell = _Device("Doorbell Camera", "doorbots")
    floodlight = _Device("Front Yard Floodlight Cam", "stickup_cams")
    chime = _Device("Master Bathroom Chime Pro", "chimes")

    assert _history_filter_devices([doorbell, chime, floodlight]) == [doorbell, floodlight]


def test_event_matches_device_supports_ring_object_and_archived_device_id():
    camera = _Device("Doorbell Camera")
    camera.id = 42
    other = _Device("Other Camera")
    other.id = 99

    assert _event_matches_device({"_device": camera}, camera) is True
    assert _event_matches_device({"_device": camera}, other) is False
    assert _event_matches_device({"device_id": "42"}, camera) is True
    assert _event_matches_device({"device_id": "99"}, camera) is False


def test_merge_favorite_events_prefers_local_archive_without_duplicates():
    remote = [
        {"id": 7, "device_id": 42, "kind": "motion"},
        {"id": 7, "device_id": 42, "kind": "motion"},
        {"id": 8, "device_id": 42, "kind": "ding"},
    ]
    archived = {
        "id": "7",
        "device_id": "42",
        "kind": "motion",
        "_favorite_id": "42-7",
        "_local_video_path": "/archive/42-7.mp4",
        "_is_local_favorite": True,
    }

    merged = _merge_favorite_events(remote, [archived])

    assert merged == [archived, remote[2]]


def test_merge_favorite_events_retains_orphans_without_stable_id():
    orphan = {
        "id": None,
        "_local_video_path": "/archive/orphan.mp4",
        "_metadata_missing": True,
    }

    assert _merge_favorite_events([], [orphan]) == [orphan]


def test_page_hidden_stops_playback_and_invalidates_pending_load():
    stopped = []
    loaded = []
    player = SimpleNamespace(
        deactivate=lambda: stopped.append(True),
        load_url=lambda url: loaded.append(url),
    )
    timeline = TimelineModel()
    timeline.update([{"id": 42}])
    item = timeline.select(0)
    page = SimpleNamespace(
        _timeline=timeline,
        _history_request_generation=3,
        _playback_request_generation=7,
        _history_loading=True,
        _pending_event_id=42,
        _player=player,
        _nav_split=SimpleNamespace(set_show_content=lambda value: loaded.append(("list", value))),
    )

    HistoryPage.on_page_hidden(page)
    HistoryPage._load_url_if_current(page, "https://example.com/recording", 7)
    HistoryPage._show_fetch_error(page, "stale error", 3)

    assert stopped == [True]
    assert loaded == [("list", False)]
    assert page._history_request_generation == 4
    assert page._playback_request_generation == 8
    assert page._history_loading is False
    assert page._pending_event_id is None
    assert not item.current and timeline.current_index() is None


def test_video_player_deactivate_stops_and_closes_fullscreen():
    calls = []
    player = SimpleNamespace(
        stop=lambda: calls.append("stop"),
        _fullscreen_window=SimpleNamespace(close=lambda: calls.append("close")),
        set_fullscreened=lambda active: calls.append(("fullscreen", active)),
    )

    _VideoPlayer.deactivate(player)

    assert calls == ["stop", "close", ("fullscreen", False)]
    assert player._fullscreen_window is None


def test_selecting_an_event_stops_the_previous_recording_before_requesting_url(monkeypatch):
    from halo_gtk import history_page

    calls = []
    event = {"id": 7, "device_id": 42}
    client = SimpleNamespace(recording_target_current=lambda *_: True)
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    page = SimpleNamespace(
        _current_event=None,
        _playback_request_generation=3,
        _history_client=client,
        _history_account_generation=2,
        _save_ui_generation=0,
        _player=SimpleNamespace(stop=lambda: calls.append("stop")),
        _update_favorite_button=lambda: None,
        _update_event_details=lambda _event: calls.append("details"),
        _nav_split=SimpleNamespace(set_show_content=lambda _value: None),
        _on_title_change=None,
        _playback_reads=history_page.LatestRead("play"),
    )
    monkeypatch.setattr(
        history_page.threading,
        "Thread",
        lambda **_kwargs: SimpleNamespace(start=lambda: calls.append("fetch")),
    )

    page._selected_recording = lambda: HistoryPage._selected_recording(page)
    page._retry_current_recording = lambda: HistoryPage._retry_current_recording(page)
    HistoryPage._on_event_selected(page, None, SimpleNamespace(_event_data=event))

    assert calls == ["stop", "details", "fetch"]
    assert page._current_event is event
    assert page._playback_request_generation == 4


def test_refresh_invalidates_pending_recording_requests(monkeypatch):
    from halo_gtk import history_page

    calls = []
    page = SimpleNamespace(
        _reset_current_event=lambda: calls.append("reset-playback"),
        _nav_split=SimpleNamespace(set_show_content=lambda _value: None),
        _list_placeholder=SimpleNamespace(
            set_title=lambda _value: None, set_description=lambda _value: None
        ),
        _clear_event_list=lambda: None,
        _reset_history_pagination=lambda: None,
        _start_history_fetch=lambda **_kwargs: calls.append("fetch"),
        _after_favorite_change=lambda: None,
    )
    monkeypatch.setattr(history_page, "get_client", lambda: SimpleNamespace(is_authenticated=True))
    monkeypatch.setattr(history_page.favorites, "request_reconcile", lambda *_args, **_kwargs: None)

    HistoryPage.refresh(page)

    assert calls == ["reset-playback", "fetch"]


def test_local_removal_preserves_same_ring_event_and_newer_playback(monkeypatch):
    from halo_gtk import history_page

    removed = {"id": 7, "device_id": 42, "_local_video_path": "clip.mp4"}
    cloud = {"id": 7, "device_id": 42}
    calls = []
    page = SimpleNamespace(
        _events=[cloud],
        _current_event=cloud,
        _reset_current_event=lambda: calls.append("reset"),
        _after_favorite_change=lambda: calls.append("rows"),
    )
    monkeypatch.setattr(history_page.favorites, "request_reconcile", lambda cb, **_: cb())
    HistoryPage._after_local_removal(page, removed)
    assert page._events == [cloud]
    assert page._current_event is cloud
    assert calls == ["rows"]
    page._current_event = dict(removed)
    HistoryPage._after_local_removal(page, removed)
    assert calls == ["rows", "reset", "rows"]


def test_favorites_rebuild_keeps_navigation_without_restarting_current_clip(monkeypatch):
    from halo_gtk import history_page

    playing = {"id": 8, "device_id": 42}
    following = {"id": 9, "device_id": 42}
    activated = []

    timeline = TimelineModel()
    event_list = SimpleNamespace(get_mapped=lambda: False)

    page = SimpleNamespace(
        _events=[playing, following],
        _current_event=dict(playing),  # Match identity even if the event dict was replaced.
        _pending_event_id=None,
        _history_exhausted=True,
        _event_list=event_list,
        _timeline=timeline,
        _list_stack=SimpleNamespace(set_visible_child_name=lambda _: None),
        _paging_actions=SimpleNamespace(remove_all=lambda: None),
        _on_event_selected=lambda _list, row: activated.append(row._event_data) or True,
        _reset_current_event=lambda: activated.append("unexpected playback reset"),
    )
    page._visible_events = lambda: page._events
    page._activate_index = lambda view, index: HistoryPage._activate_index(page, view, index)
    page._fill_event_rows = lambda: HistoryPage._fill_event_rows(page)
    page._select_adjacent_event = lambda offset: HistoryPage._select_adjacent_event(page, offset)
    monkeypatch.setattr(history_page._cfg, "load", lambda: {"event_history_next_auto_play": True})

    page._fill_event_rows()

    assert timeline.selection.get_selected_item()._event_data is playing
    assert timeline.store.get_item(0).current
    assert activated == []
    # Moving keyboard selection must not change the player or autoplay origin.
    timeline.selection.set_selected(1)
    assert timeline.current_index() == 0 and not timeline.store.get_item(1).current
    HistoryPage._on_playback_finished(page)
    assert timeline.selection.get_selected_item()._event_data is following
    assert timeline.store.get_item(1).current and not timeline.store.get_item(0).current
    timeline.selection.set_selected(0)
    HistoryPage._select_adjacent_event(page, -1)
    assert timeline.selection.get_selected_item()._event_data is playing
    assert timeline.store.get_item(0).current and not timeline.store.get_item(1).current
    assert activated == [following, playing]


def test_timeline_tracks_current_item_through_reordering_and_rejected_selection():
    timeline = TimelineModel()
    first, second = {"id": 1}, {"id": 2}
    timeline.update([first, second])
    current = timeline.select(0)
    timeline.update([second, first])
    assert current.current and timeline.current_index() == 1
    page = SimpleNamespace(_timeline=timeline, _on_event_selected=lambda *_: False)
    timeline.selection.set_selected(0)
    HistoryPage._activate_index(page, None, 0)
    assert timeline.current_index() == 1
    timeline.update([second])
    assert not current.current and timeline.current_index() is None


def test_queued_end_of_stream_does_not_restart_autoplay_after_stop(monkeypatch):
    from halo_gtk import history_page

    queued = []
    player = SimpleNamespace(
        _playback_generation=3,
        _handle_eos=lambda generation: _VideoPlayer._handle_eos(player, generation),
    )
    monkeypatch.setattr(
        history_page.GLib, "idle_add", lambda callback, *args: queued.append((callback, args))
    )

    _VideoPlayer._on_eos(player)
    player._playback_generation += 1  # stop() or loading another recording
    callback, args = queued[0]

    # No scrubber, polling or completion callback should be touched for the old clip.
    assert callback(*args) is False


def test_explicit_activity_target_replaces_previous_camera_and_alarm_before_fetch(monkeypatch):
    from unittest.mock import Mock

    from halo_gtk import history_page

    client = SimpleNamespace(is_authenticated=True)
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    monkeypatch.setattr(history_page.favorites, "request_reconcile", Mock())
    for old_index in (1, 3):
        page = HistoryPage.__new__(HistoryPage)
        page._device_options = [SimpleNamespace(id=11), SimpleNamespace(id=22)]
        page._selected_device_index = old_index
        page._alarm_history_active = old_index == 3
        page._alarm_history = Mock()
        page._mode_stack = Mock()
        page._active_filter_keys = {"favorite"}
        page._staged_filter_keys = {"motion"}
        page._list_placeholder = Mock()
        page._nav_split = Mock()
        for method in (
            "_reset_current_event",
            "_sync_filter_buttons",
            "_hide_filter_panel",
            "_clear_event_list",
            "_reset_history_pagination",
        ):
            setattr(page, method, Mock())
        queried = []
        page._start_history_fetch = lambda page=page, queried=queried, **kw: queried.append(
            page._selected_history_device_ids()
        )
        page.refresh(filter_device_id=22, select_event_id=4)
        assert queried == [{22}]
        assert not page._active_filter_keys and not page._alarm_history_active
        assert page._pending_event_id == 4


def test_notification_target_requires_event_and_camera():
    from halo_gtk.history_page import _matches_history_target

    assert not _matches_history_target({"id": None, "device_id": 2}, 2, 5)
    assert not _matches_history_target({"id": 5, "device_id": 1}, 2, 5)
    assert _matches_history_target({"id": "5", "_device": SimpleNamespace(id=2)}, 2, 5)


def test_motion_filter_includes_classified_motion_while_specific_filters_stay_narrow():
    for kind, category in (
        ("vehicle", "vehicle"),
        ("human", "person"),
        ("package_delivery", "package"),
    ):
        event = {"kind": "motion", "cv_properties": {"detection_type": kind}}
        assert HistoryPage._event_matches_filter(None, event, "motion")
        assert HistoryPage._event_matches_filter(None, event, category)
        assert not HistoryPage._event_matches_filter(None, event, "default_ring")
    assert not HistoryPage._event_matches_filter(None, {"kind": "ding"}, "motion")


def test_combined_timeline_marks_gap_until_busy_camera_catches_up():
    busy, quiet = SimpleNamespace(id=1), SimpleNamespace(id=2)
    now = datetime(2026, 8, 3, 12, tzinfo=UTC)
    rows = [{"_device": busy, "created_at": now - timedelta(minutes=n)} for n in range(50)]
    rows.append({"_device": quiet, "created_at": now - timedelta(days=2)})
    notice = HistoryPage._coverage_notice(rows, {1, 2})
    assert "incomplete" in notice
    assert clock_label((now - timedelta(minutes=49)).astimezone()) in notice
    rows.append({"_device": busy, "created_at": now - timedelta(days=3)})
    assert HistoryPage._coverage_notice(rows, {1}) is None
    assert HistoryPage._coverage_notice(rows, set()) is None
    assert "incomplete" in HistoryPage._coverage_notice(rows, {3})
