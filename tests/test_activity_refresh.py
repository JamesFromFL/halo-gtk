"""Activity ordering, page boundaries and navigation feedback."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from halo_gtk import camera_history, history_page
from halo_gtk.history_page import HistoryPage
from halo_gtk.timeline import TimelineModel


def test_merged_favorites_keep_local_copy_in_date_order():
    start = datetime.now(UTC)
    old = {"id": 1, "device_id": 4, "created_at": start}
    new = {"id": 2, "device_id": 4, "created_at": start + timedelta(hours=1)}
    archived = {**old, "_is_local_favorite": True}
    assert history_page._merge_favorite_events([old], [archived, new]) == [new, archived]


def test_reused_row_loses_day_header_when_an_earlier_page_interleaves():
    timeline = TimelineModel(day_key=history_page._event_day)
    today = datetime.now().astimezone().replace(hour=12)
    newest = {"created_at": today}
    yesterday = {"created_at": today - timedelta(days=1)}
    extra = {"created_at": today - timedelta(hours=22)}
    timeline.update([newest, yesterday])
    current = timeline.select(1)
    assert current.starts_day
    timeline.update([newest, extra, yesterday])
    assert timeline.current_index() == 2 and not current.starts_day
    assert timeline.store.get_item(1).starts_day
    timeline.update([newest, yesterday])
    assert current.starts_day


def test_failed_append_shows_error_and_resets_progress(monkeypatch):
    client = Mock()
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    page = HistoryPage.__new__(HistoryPage)
    page._history_client = client
    page._history_loading = False
    page._history_exhausted = False
    page._history_failed_device_ids = set()
    page._history_exhausted_device_ids = set()
    page._history_older_than_by_device = {5: 123}
    page._selected_history_device_ids = lambda: {5}
    page._history_request_generation = 3
    page._active_filter_keys = set()
    page._history_reads = Mock()
    page._paging_actions = Mock()
    page._paging_spinner = Mock()
    page._show_save_toast = Mock()
    page._start_history_fetch(append=True)
    page._paging_actions.set_sensitive.assert_called_once_with(False)
    page._paging_spinner.set_spinning.assert_called_once_with(True)
    page._show_fetch_error("unavailable", 3, client, append=True)
    page._show_save_toast.assert_called_once()
    page._paging_actions.set_sensitive.assert_called_with(True)
    page._paging_spinner.set_spinning.assert_called_with(False)
    assert page._history_older_than_by_device == {5: 123}


def test_new_notification_offers_scoped_retry_instead_of_older_events(monkeypatch):
    client = Mock()
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    page = HistoryPage.__new__(HistoryPage)
    page._history_request_generation = 3
    page._alarm_history_active = False
    page._pending_event_id = 19
    page._history_failed_device_ids = set()
    page._history_exhausted = False
    page._history_seen_keys = {(5, 17), (5, 18), (7, 80)}
    page._selected_history_device_ids = lambda: {5}
    page._show_save_toast = Mock()
    page.show_event_by_id = Mock()
    page._explain_missing_notification(3, client)
    kwargs = page._show_save_toast.call_args.kwargs
    assert kwargs["button_label"] == "Retry"
    kwargs["callback"]()
    page._history_request_generation += 1
    kwargs["callback"]()
    page.show_event_by_id.assert_called_once_with(5, 19)


def test_one_malformed_event_does_not_lose_page_or_cursor():
    camera = SimpleNamespace(
        id=4,
        family="doorbots",
        async_history=AsyncMock(
            return_value=[{"id": 123}, None, {"id": "bad"}, {"id": True}, {"id": "99"}, {}]
        ),
    )
    result = asyncio.run(camera_history.read_camera_page([camera], threading.Event(), limit=50))
    assert not result.failed and result.cursors == {4: 99}
    assert [row["id"] for row in result.events] == [123, "99"]


def test_previous_year_is_visible_on_list_and_details():
    previous = datetime.now().astimezone().replace(month=6, day=10)
    previous = previous.replace(year=previous.year - 1)
    assert str(previous.year) in history_page._event_datetime_label(previous)
    assert str(previous.year) in history_page._event_list_time_parts(previous)[0]


def test_compact_back_retires_selection_when_playback_closes():
    page = SimpleNamespace(
        _reset_current_event=Mock(), _player=Mock(), _playback_request_generation=2
    )
    split = SimpleNamespace(get_collapsed=lambda: True, get_show_content=lambda: False)
    HistoryPage._on_content_changed(page, split, None)
    page._player.deactivate.assert_called_once()
    page._reset_current_event.assert_called_once()
