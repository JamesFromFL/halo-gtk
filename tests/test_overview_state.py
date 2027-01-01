"""Synthetic coverage of Overview's reported alarm state and priority."""

from dataclasses import replace

import pytest

from halo_gtk.alarm import (
    AlarmAccountSnapshot,
    AlarmAssetSnapshot,
    AlarmConnectionStatus,
    AlarmDeviceKind,
    AlarmDeviceSnapshot,
    AlarmInventoryStatus,
    AlarmLocationSnapshot,
    AlarmMode,
    AlarmPhase,
    AlarmServiceStatus,
    AlarmSignal,
    TriState,
)
from halo_gtk.overview_state import SecuritySummary, security_summary


def _location(name="Home", *, phase=AlarmPhase.IDLE, mode=AlarmMode.DISARMED):
    asset = AlarmAssetSnapshot(
        location_id=name,
        asset_id="hub",
        devices=(
            AlarmDeviceSnapshot(
                name, "hub", "panel", kind=AlarmDeviceKind.SECURITY_PANEL, mode=mode, phase=phase
            ),
        ),
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
    )
    return AlarmLocationSnapshot(
        location_id=name,
        name=name,
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
        mode=mode,
        phase=phase,
        signal=AlarmSignal.NONE,
        triggered=TriState.INACTIVE,
        assets=(asset,),
    )


def _snapshot(*locations, status=AlarmServiceStatus.ONLINE):
    return AlarmAccountSnapshot(locations=locations, status=status)


def test_signed_out_summary_does_not_reveal_cached_security_state():
    alarm = replace(_location(), triggered=TriState.ACTIVE)

    assert security_summary(_snapshot(alarm), signed_in=False) == SecuritySummary(
        "Welcome to Halo", "Sign in to see your cameras and security devices."
    )


@pytest.mark.parametrize(
    "snapshot", [None, _snapshot(), _snapshot(status=AlarmServiceStatus.ERROR)]
)
def test_missing_security_observations_are_not_presented_as_safe(snapshot):
    assert security_summary(snapshot, signed_in=True) == SecuritySummary(
        "Security status unavailable", "Open Security for connection details."
    )


def test_camera_only_account_gets_camera_guidance():
    result = security_summary(_snapshot(status=AlarmServiceStatus.NO_SYSTEM), signed_in=True)

    assert result == SecuritySummary(
        "Your cameras, together", "Open a camera to watch, or browse Activity."
    )


@pytest.mark.parametrize(
    ("mode", "title", "severity"),
    [
        (AlarmMode.DISARMED, "Alarm disarmed", "neutral"),
        (AlarmMode.HOME, "Armed · Home", "success"),
        (AlarmMode.AWAY, "Armed · Away", "success"),
    ],
)
def test_current_mode_is_reported_without_a_sensor_safety_or_camera_privacy_claim(
    mode, title, severity
):
    result = security_summary(_snapshot(_location(mode=mode)), signed_in=True)

    assert result == SecuritySummary(title, "Home · Reported by Ring", severity)


@pytest.mark.parametrize(
    "location",
    [_location(mode=AlarmMode.UNKNOWN), _location(phase=AlarmPhase.UNKNOWN)],
)
def test_unknown_mode_or_phase_does_not_claim_the_alarm_is_disarmed(location):
    assert security_summary(_snapshot(location), signed_in=True) == SecuritySummary(
        "Alarm state unknown", "Home · Open Security for details.", "warning"
    )


@pytest.mark.parametrize("stale_source", ["service", "connection", "inventory", "asset"])
def test_stale_observations_take_priority_over_retained_transition(stale_source):
    location = _location(phase=AlarmPhase.ENTRY_DELAY)
    status = AlarmServiceStatus.ONLINE
    if stale_source == "service":
        status = AlarmServiceStatus.OFFLINE
    elif stale_source == "connection":
        location = replace(
            location,
            connection=AlarmConnectionStatus.OFFLINE,
            assets=(replace(location.assets[0], connection=AlarmConnectionStatus.OFFLINE),),
        )
    elif stale_source == "inventory":
        location = replace(
            location,
            inventory=AlarmInventoryStatus.PARTIAL,
            assets=(replace(location.assets[0], inventory=AlarmInventoryStatus.PARTIAL),),
        )
    else:
        location = replace(location, assets=(replace(location.assets[0], stale=True),))

    result = security_summary(_snapshot(location, status=status), signed_in=True)

    assert result == SecuritySummary(
        "Security status needs attention",
        "Some observations are unavailable or out of date."
        if stale_source == "service"
        else "Home unavailable",
        "warning",
    )


def test_multiple_idle_locations_do_not_imply_one_shared_mode():
    snapshot = _snapshot(_location(), _location("Office", mode=AlarmMode.AWAY))

    assert security_summary(snapshot, signed_in=True) == SecuritySummary(
        "2 security locations", "Open Security to check each location's reported mode."
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_entry_delay_takes_priority_over_exit_delay_across_locations(reverse):
    locations = (
        _location("Office", phase=AlarmPhase.EXIT_DELAY),
        _location("Home", phase=AlarmPhase.ENTRY_DELAY),
    )
    if reverse:
        locations = tuple(reversed(locations))

    assert security_summary(_snapshot(*locations), signed_in=True) == SecuritySummary(
        "Entry delay", "Home · Check the alarm in Security.", "warning"
    )


@pytest.mark.parametrize(
    ("phase", "title", "detail"),
    [
        (AlarmPhase.ENTRY_DELAY, "Entry delay", "Check the alarm in Security."),
        (AlarmPhase.EXIT_DELAY, "Alarm arming", "Waiting for the confirmed mode."),
    ],
)
def test_transition_summary_names_only_affected_locations(phase, title, detail):
    snapshot = _snapshot(
        _location("Home", phase=phase),
        _location("Office"),
        _location("Cabin", phase=phase),
    )

    assert security_summary(snapshot, signed_in=True) == SecuritySummary(
        title, f"Home, Cabin · {detail}", "warning"
    )


@pytest.mark.parametrize(
    "evidence",
    [
        {"triggered": TriState.ACTIVE},
        {"phase": AlarmPhase.ALARMING},
        {"signal": AlarmSignal.FIRE},
    ],
)
def test_reported_alarm_takes_priority_over_delays_and_lost_connection(evidence):
    alarm = replace(_location("Office"), **evidence)
    snapshot = _snapshot(
        _location(phase=AlarmPhase.ENTRY_DELAY), alarm, status=AlarmServiceStatus.OFFLINE
    )

    assert security_summary(snapshot, signed_in=True) == SecuritySummary(
        "Alarm reported", "Office · Open Security for current details.", "error"
    )


@pytest.mark.parametrize("other", ["bridge", "second-home"])
@pytest.mark.parametrize(
    "phase,title", [(AlarmPhase.ENTRY_DELAY, "Entry delay"), (AlarmPhase.IDLE, "Armed · Away")]
)
def test_unrelated_gaps_do_not_hide_a_current_panel(other, phase, title):
    location = _location(mode=AlarmMode.AWAY, phase=phase)
    if other == "bridge":
        bridge = AlarmAssetSnapshot(
            "Home",
            "bridge",
            kind="beams_bridge_v1",
            connection=AlarmConnectionStatus.OFFLINE,
            stale=True,
        )
        locations = (
            replace(
                location, inventory=AlarmInventoryStatus.PARTIAL, assets=(*location.assets, bridge)
            ),
        )
    else:
        offline = _location("Other")
        locations = (location, replace(offline, assets=(replace(offline.assets[0], stale=True),)))
    result = security_summary(
        _snapshot(*locations, status=AlarmServiceStatus.DEGRADED), signed_in=True
    )
    assert result.title == title
    assert "Home" in result.detail
    assert "unavailable" in result.detail


def test_lighting_only_locations_do_not_request_alarm_attention():
    from halo_gtk.alarm_page import _location_state_title

    lights = AlarmLocationSnapshot(
        "yard",
        assets=(
            AlarmAssetSnapshot(
                "yard",
                "hub",
                kind="beams_bridge_v1",
                connection=AlarmConnectionStatus.ONLINE,
                inventory=AlarmInventoryStatus.COMPLETE,
            ),
        ),
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
    )
    summary = security_summary(_snapshot(lights), signed_in=True)
    assert summary.severity == "neutral"
    assert _location_state_title(lights) == "Smart Lighting"
    home = _location(mode=AlarmMode.HOME)
    assert security_summary(_snapshot(lights, home), signed_in=True) == security_summary(
        _snapshot(home), signed_in=True
    )
    missing = replace(lights, assets=(replace(lights.assets[0], kind="base_station_v1"),))
    assert security_summary(_snapshot(missing), signed_in=True).severity == "warning"


def _offline(name):
    loc = _location(name)
    return replace(
        loc,
        connection=AlarmConnectionStatus.OFFLINE,
        assets=(replace(loc.assets[0], connection=AlarmConnectionStatus.OFFLINE),),
    )


def test_unavailable_home_is_named_alongside_the_reporting_home():
    snapshot = _snapshot(_offline("Cabin"), _location(), status=AlarmServiceStatus.DEGRADED)
    assert security_summary(snapshot, signed_in=True) == SecuritySummary(
        "Alarm disarmed", "Home · Reported by Ring · Cabin unavailable", "warning"
    )


@pytest.mark.parametrize(
    "missing,detail",
    [
        ((_offline("Cabin"),), "Cabin unavailable"),
        ((replace(_offline("Cabin"), name=""),), "1 location unavailable"),
        ((_offline("Cabin"), _offline("Shop")), "2 locations unavailable"),
    ],
)
def test_location_total_includes_unavailable_homes(missing, detail):
    snapshot = _snapshot(
        _location(), _location("Office"), *missing, status=AlarmServiceStatus.DEGRADED
    )
    summary = security_summary(snapshot, signed_in=True)
    assert summary.title == f"{len(snapshot.locations)} security locations"
    assert detail in summary.detail and "devices unavailable" not in summary.detail
    assert summary.severity == "warning"


def test_entry_delay_keeps_home_and_device_gaps_distinct():
    home = replace(_location(phase=AlarmPhase.ENTRY_DELAY), inventory=AlarmInventoryStatus.PARTIAL)
    snapshot = _snapshot(home, _offline("Cabin"), status=AlarmServiceStatus.DEGRADED)
    summary = security_summary(snapshot, signed_in=True)
    assert summary.title == "Entry delay"
    assert "Cabin unavailable" in summary.detail
    assert "Some devices unavailable" in summary.detail
    assert summary.severity == "warning"


@pytest.mark.parametrize(
    "locations,detail",
    [
        ((_offline("Cabin"),), "Cabin unavailable"),
        ((_offline("Cabin"), _offline("Office")), "2 locations unavailable"),
    ],
)
def test_all_locations_offline_do_not_imply_a_current_mode(locations, detail):
    summary = security_summary(
        _snapshot(*locations, status=AlarmServiceStatus.OFFLINE), signed_in=True
    )
    assert summary == SecuritySummary("Security status needs attention", detail, "warning")
