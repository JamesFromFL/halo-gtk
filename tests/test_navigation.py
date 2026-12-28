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
