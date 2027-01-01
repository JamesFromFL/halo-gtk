from datetime import datetime
from types import SimpleNamespace

import pytest

from halo_gtk import display_time
from halo_gtk.navigation import ACCELERATORS, DESTINATIONS


@pytest.mark.parametrize("format_name,expected", [("12h", "10:05 PM"), ("24h", "22:05")])
def test_wall_and_activity_follow_desktop_clock(monkeypatch, format_name, expected):
    monkeypatch.setattr(
        display_time, "_desktop_clock", lambda: SimpleNamespace(get_string=lambda _: format_name)
    )
    assert display_time.clock_label(datetime(2026, 4, 1, 22, 5)) == expected


def test_keyboard_map_has_distinct_actions_for_all_views():
    assert len(set(ACCELERATORS.values())) == len(ACCELERATORS)
    assert all(f"win.{page}" in ACCELERATORS for page in DESTINATIONS)


def test_clock_without_day_period_distinguishes_morning_and_afternoon(monkeypatch):
    monkeypatch.setattr(
        display_time, "_desktop_clock", lambda: SimpleNamespace(get_string=lambda _: "12h")
    )

    class NoPeriod(datetime):
        def strftime(self, fmt):
            return super().strftime(fmt.replace("%p", ""))

    assert display_time.clock_label(NoPeriod(2026, 4, 1, 3, 5)) == "03:05"
    assert display_time.clock_label(NoPeriod(2026, 4, 1, 15, 5), seconds=True) == "15:05:00"


def test_f5_refreshes_activity_only_and_keeps_camera():
    from halo_gtk.history_page import HistoryPage
    from halo_gtk.window import RingWindow

    assert ACCELERATORS["win.refresh-activity"] == "F5"
    requests = []
    page = SimpleNamespace(
        _selected_history_device_ids=lambda: {12}, refresh=lambda **kwargs: requests.append(kwargs)
    )
    page.refresh_activity = lambda: HistoryPage.refresh_activity(page)
    window = SimpleNamespace(_active_page_name="history", _history_page=page)
    RingWindow._navigate(window, None, None, "refresh-activity")
    assert requests == [{"filter_device_id": 12}]
    window._active_page_name = "alarm"
    RingWindow._navigate(window, None, None, "refresh-activity")
    assert len(requests) == 1


def test_retry_only_shown_for_active_history_failure():
    from unittest.mock import Mock

    from halo_gtk.history_page import HistoryPage

    page = SimpleNamespace(
        _history_request_generation=3,
        _retry_button=Mock(),
        _set_paging_busy=Mock(),
        _list_placeholder=Mock(),
        _list_stack=Mock(),
        _timeline=Mock(),
        _paging_actions=Mock(),
    )
    HistoryPage._show_fetch_error(page, "old", 2)
    page._retry_button.set_visible.assert_not_called()
    HistoryPage._show_fetch_error(page, "offline", 3)
    page._retry_button.set_visible.assert_called_once_with(True)
    HistoryPage._clear_event_list(page)
    page._retry_button.set_visible.assert_called_with(False)
