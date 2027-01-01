"""Exercise real mode and bypass dialogs with a synthetic panel and request recorder."""

import os
from dataclasses import replace

import gi
import pytest

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk  # noqa: E402

from tests.test_alarm_page import (  # noqa: E402
    AlarmMode,
    AlarmPage,
    AlarmPhase,
    TriState,
    _Client,
    _device,
    _location,
    _snapshot,
)
from tests.test_keypad_native import settle  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("HALO_NATIVE_LAYOUT_TESTS") != "1", reason="Requires isolated GTK display"
)


@pytest.mark.parametrize("bypass", [False, True])
@pytest.mark.parametrize("action", ["cancel", "confirm", "expired"])
def test_real_alarm_dialog_requires_current_confirmation(action, bypass):
    Adw.init()
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    sensor = replace(_device("front", faulted=TriState.ACTIVE), name="A & B <door>")
    location = _location(devices=(sensor,))
    client = _Client(_snapshot(location))
    page = AlarmPage()
    page._snapshot = client.snapshot
    page._alarm_client = client
    page._selected_location_id = location.location_id
    page._approval_ids[location.location_id] = "approved"
    window = Adw.Window(default_width=480, default_height=760)
    window.set_content(page)
    window.present()
    try:
        if bypass:
            page._present_bypass_dialog(client, location, AlarmMode.AWAY, ("front",), (sensor,))
        else:
            page._present_mode_confirmation(client, location, AlarmMode.AWAY)
        settle()
        dialog = window.get_visible_dialog()
        assert isinstance(dialog, Adw.AlertDialog)
        assert dialog.get_close_response() == dialog.get_default_response() == "cancel"
        assert not client.requests
        if action == "expired":
            page._approval_ids.clear()
        dialog.emit(
            "response", "cancel" if action == "cancel" else "bypass" if bypass else "confirm"
        )
        if action == "confirm":
            assert client.requests == [
                (
                    "home",
                    AlarmMode.AWAY,
                    {
                        "approval_id": "approved",
                        "expected_revision": location.revision,
                        "bypass_ids": ("front",) if bypass else (),
                    },
                )
            ]
        else:
            assert not client.requests
        dialog.force_close()
    finally:
        window.destroy()
        settle()


def test_transition_notice_has_no_countdown_for_ambiguous_timestamps():
    Adw.init()
    page = AlarmPage()
    try:
        page._render_location(
            replace(_location(phase=AlarmPhase.ENTRY_DELAY), transition_deadline=1)
        )
        assert page._transition_label.get_visible()
        assert page._transition_label.get_label() == "Transition in progress"
        page._render_location(_location())
        assert not page._transition_label.get_visible()
    finally:
        page.close()


@pytest.mark.parametrize("change", ["faults", "mode", "phase"])
def test_open_disarm_dialog_checks_panel_state_instead_of_telemetry(change):
    Adw.init()
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    location = _location(mode=AlarmMode.AWAY, phase=AlarmPhase.ENTRY_DELAY)
    client = _Client(_snapshot(location))
    page = AlarmPage()
    page._snapshot = client.snapshot
    page._alarm_client = client
    page._selected_location_id = "home"
    page._approval_ids["home"] = "approved"
    window = Adw.Window(default_width=480, default_height=760)
    window.set_content(page)
    window.present()
    try:
        page._present_mode_confirmation(client, location, AlarmMode.DISARMED)
        settle()
        dialog = window.get_visible_dialog()
        current = _location(
            mode=AlarmMode.HOME if change == "mode" else location.mode,
            phase=AlarmPhase.IDLE if change == "phase" else location.phase,
            revision=5,
        )
        if change == "faults":
            panel = replace(current.security_panel, faulted_device_ids=("front",), battery_level=89)
            current = replace(
                current, assets=(replace(current.assets[0], devices=(panel, _device("front"))),)
            )
        page._snapshot = _snapshot(current)
        dialog.emit("response", "confirm")
        assert len(client.requests) == int(change == "faults")
        dialog.force_close()
    finally:
        window.destroy()
        settle()
