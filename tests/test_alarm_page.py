"""Focused tests for the Ring Alarm page contract."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from halo_gtk import alarm_page as alarm_page_module
from halo_gtk.alarm import (
    AlarmAccountSnapshot,
    AlarmAssetSnapshot,
    AlarmCommandResult,
    AlarmCommandStatus,
    AlarmConnectionStatus,
    AlarmDeviceKind,
    AlarmDeviceSnapshot,
    AlarmInventoryStatus,
    AlarmLocationSnapshot,
    AlarmMode,
    AlarmOperationSnapshot,
    AlarmOperationStatus,
    AlarmPhase,
    AlarmServiceStatus,
    AlarmSignal,
    TriState,
)
from halo_gtk.alarm_page import (
    AlarmPage,
    _device_state,
    _location_state_title,
)


def _device(
    zid: str = "sensor-1",
    *,
    asset_id: str = "hub-1",
    kind: AlarmDeviceKind = AlarmDeviceKind.CONTACT_SENSOR,
    connection: AlarmConnectionStatus = AlarmConnectionStatus.ONLINE,
    stale: bool = False,
    contact: TriState = TriState.UNKNOWN,
    smoke: TriState = TriState.UNKNOWN,
    faulted: TriState = TriState.UNKNOWN,
    battery_low: TriState = TriState.UNKNOWN,
    ac_power: TriState = TriState.UNKNOWN,
) -> AlarmDeviceSnapshot:
    return AlarmDeviceSnapshot(
        location_id="home",
        asset_id=asset_id,
        zid=zid,
        name="Front Door",
        kind=kind,
        connection=connection,
        stale=stale,
        contact=contact,
        smoke=smoke,
        faulted=faulted,
        battery_low=battery_low,
        ac_power=ac_power,
    )


def _location(
    *,
    revision: int = 4,
    mode: AlarmMode = AlarmMode.DISARMED,
    phase: AlarmPhase = AlarmPhase.IDLE,
    signal: AlarmSignal = AlarmSignal.NONE,
    triggered: TriState = TriState.INACTIVE,
    devices: tuple[AlarmDeviceSnapshot, ...] = (),
    can_set_mode: bool = True,
) -> AlarmLocationSnapshot:
    panel = AlarmDeviceSnapshot(
        location_id="home",
        asset_id="hub-1",
        zid="panel-1",
        name="Security Panel",
        kind=AlarmDeviceKind.SECURITY_PANEL,
        connection=AlarmConnectionStatus.ONLINE,
        mode=mode,
        phase=phase,
        signal=signal,
        revision=revision,
    )
    asset = AlarmAssetSnapshot(
        location_id="home",
        asset_id="hub-1",
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
        devices=(panel, *devices),
        revision=revision,
    )
    return AlarmLocationSnapshot(
        location_id="home",
        name="Home",
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
        mode=mode,
        phase=phase,
        signal=signal,
        triggered=triggered,
        assets=(asset,),
        can_set_mode=can_set_mode,
        revision=revision,
    )


def _snapshot(location: AlarmLocationSnapshot, *, generation: int = 3, revision: int = 8):
    return AlarmAccountSnapshot(
        generation=generation,
        revision=revision,
        status=AlarmServiceStatus.ONLINE,
        locations=(location,),
    )


def test_sensor_state_never_presents_stale_contact_as_current():
    current = _device(contact=TriState.INACTIVE)
    stale = _device(stale=True, contact=TriState.ACTIVE)

    assert _device_state(current) == ("Closed", "success")
    assert _device_state(stale) == ("Last reported: Open", "warning")


def test_sensor_state_preserves_unknown_and_life_safety_alarm():
    unknown = _device(connection=AlarmConnectionStatus.ONLINE)
    smoke = _device(
        kind=AlarmDeviceKind.SMOKE_ALARM,
        smoke=TriState.ACTIVE,
    )

    assert _device_state(unknown) == ("Status unknown", "neutral")
    assert _device_state(smoke) == ("Smoke detected", "error")


def test_fault_and_low_battery_override_a_normally_closed_contact():
    faulted = _device(contact=TriState.INACTIVE, faulted=TriState.ACTIVE)
    low_battery = _device(contact=TriState.INACTIVE, battery_low=TriState.ACTIVE)

    assert _device_state(faulted) == ("Faulted", "warning")
    assert _device_state(low_battery) == ("Low battery", "warning")


def test_location_title_prioritizes_active_alarm_over_other_fields():
    location = _location(
        mode=AlarmMode.HOME,
        phase=AlarmPhase.ALARMING,
        signal=AlarmSignal.FIRE,
        triggered=TriState.ACTIVE,
    )

    assert _location_state_title(location) == "Fire alarm active"


def test_location_title_treats_known_emergency_signal_as_active_evidence():
    location = _location(
        mode=AlarmMode.HOME,
        phase=AlarmPhase.IDLE,
        signal=AlarmSignal.FIRE,
        triggered=TriState.UNKNOWN,
    )

    assert _location_state_title(location) == "Fire alarm active"


def test_security_panel_row_prioritizes_active_alarm_over_disarmed_mode():
    panel = _location(mode=AlarmMode.DISARMED).security_panel
    fire = replace(panel, signal=AlarmSignal.FIRE)
    alarming = replace(panel, phase=AlarmPhase.ALARMING)

    assert _device_state(fire) == ("Fire alarm active", "error")
    assert _device_state(alarming) == ("Alarm active", "error")
    assert _device_state(replace(fire, stale=True)) == (
        "Last reported: Fire alarm active",
        "warning",
    )


def test_ac_power_loss_overrides_online_system_device_state():
    keypad = _device(
        kind=AlarmDeviceKind.KEYPAD,
        ac_power=TriState.INACTIVE,
    )

    assert _device_state(keypad) == ("AC power lost", "warning")


class _ModeWidget:
    def __init__(self):
        self.sensitive = True
        self.css_classes = set()
        self.label = ""
        self.spinning = False

    def set_sensitive(self, value):
        self.sensitive = value

    def add_css_class(self, value):
        self.css_classes.add(value)

    def remove_css_class(self, value):
        self.css_classes.discard(value)

    def set_label(self, value):
        self.label = value

    def start(self):
        self.spinning = True

    def stop(self):
        self.spinning = False


def _mode_controls():
    return SimpleNamespace(
        _command_pending=False,
        _pending_location_id=None,
        _location_ids=("home", "other"),
        _location_selector=_ModeWidget(),
        _mode_buttons={
            mode: _ModeWidget() for mode in (AlarmMode.DISARMED, AlarmMode.HOME, AlarmMode.AWAY)
        },
        _command_spinner=_ModeWidget(),
        _command_status=_ModeWidget(),
    )


@pytest.mark.parametrize("mode", [AlarmMode.DISARMED, AlarmMode.HOME, AlarmMode.AWAY])
def test_mode_choices_highlight_only_reported_mode_and_keep_confirmation_copy(mode):
    page = _mode_controls()
    for button in page._mode_buttons.values():
        button.add_css_class("halo-mode-selected")

    AlarmPage._refresh_mode_controls(page, _location(mode=mode))

    for button_mode, button in page._mode_buttons.items():
        assert ("halo-mode-selected" in button.css_classes) is (button_mode is mode)
        assert button.sensitive is (button_mode is not mode)
    assert page._location_selector.sensitive
    assert not page._command_spinner.spinning
    assert "Changes require confirmation" in page._command_status.label


@pytest.mark.parametrize("pending_source", ["page", "service"])
def test_pending_mode_choices_keep_reported_state_without_enabling_another_request(pending_source):
    page = _mode_controls()
    location = _location(mode=AlarmMode.DISARMED)
    if pending_source == "page":
        page._command_pending = True
        page._pending_location_id = location.location_id
        page._pending_message = "Submitting the mode request…"
    else:
        location = replace(
            location,
            operation=AlarmOperationSnapshot(
                operation_id=1,
                target=AlarmMode.AWAY,
                status=AlarmOperationStatus.WAITING,
            ),
        )

    AlarmPage._refresh_mode_controls(page, location)

    assert all(not button.sensitive for button in page._mode_buttons.values())
    assert "halo-mode-selected" in page._mode_buttons[AlarmMode.DISARMED].css_classes
    assert "halo-mode-selected" not in page._mode_buttons[AlarmMode.AWAY].css_classes
    assert not page._location_selector.sensitive
    assert page._command_spinner.spinning
    assert page._command_status.label == (
        "Submitting the mode request…"
        if pending_source == "page"
        else "Waiting for Ring to confirm the mode change…"
    )


def test_unavailable_mode_choices_keep_the_reported_state_and_reason():
    page = _mode_controls()
    location = replace(
        _location(mode=AlarmMode.HOME, can_set_mode=False),
        command_unavailable_reason="panel-inventory-incomplete",
    )

    AlarmPage._refresh_mode_controls(page, location)

    assert all(not button.sensitive for button in page._mode_buttons.values())
    assert "halo-mode-selected" in page._mode_buttons[AlarmMode.HOME].css_classes
    assert page._command_status.label == "Halo is still loading the security panel."
    assert page._location_selector.sensitive


def test_uncertain_mode_request_does_not_select_the_requested_target():
    page = _mode_controls()
    location = replace(
        _location(),
        operation=AlarmOperationSnapshot(
            operation_id=1,
            target=AlarmMode.AWAY,
            status=AlarmOperationStatus.OUTCOME_UNKNOWN,
        ),
    )

    AlarmPage._refresh_mode_controls(page, location)

    assert "halo-mode-selected" in page._mode_buttons[AlarmMode.DISARMED].css_classes
    assert "halo-mode-selected" not in page._mode_buttons[AlarmMode.AWAY].css_classes
    assert not page._command_spinner.spinning
    assert "outcome is unknown" in page._command_status.label
    assert "Refresh and review" in page._command_status.label


def test_reported_mode_confirmation_preserves_exit_delay_notice():
    page = _mode_controls()
    location = replace(
        _location(mode=AlarmMode.AWAY, phase=AlarmPhase.EXIT_DELAY),
        operation=AlarmOperationSnapshot(
            operation_id=1,
            target=AlarmMode.AWAY,
            status=AlarmOperationStatus.REPORTED_TARGET,
        ),
    )

    AlarmPage._refresh_mode_controls(page, location)

    assert "halo-mode-selected" in page._mode_buttons[AlarmMode.AWAY].css_classes
    assert page._command_status.label == "Ring reports Away mode; exit delay is in progress."


def test_retained_ac_power_never_overrides_offline_base_station():
    base_station = _device(
        kind=AlarmDeviceKind.BASE_STATION,
        connection=AlarmConnectionStatus.OFFLINE,
        ac_power=TriState.ACTIVE,
    )

    assert _device_state(base_station) == ("Offline", "warning")


class _Client:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot
        self.added = []
        self.removed = []
        self.requests = []
        self.last_future = None

    def add_alarm_callback(self, callback):
        self.added.append(callback)

    def remove_alarm_callback(self, callback):
        self.removed.append(callback)

    def get_alarm_snapshot(self):
        return self.snapshot

    def request_alarm_mode(self, location_id, target, **kwargs):
        self.requests.append((location_id, target, kwargs))
        self.last_future = _Future()
        return self.last_future


class _Future:
    def __init__(self, result=None):
        self.callback = None
        self._result = result

    def add_done_callback(self, callback):
        self.callback = callback

    def result(self):
        return self._result


def test_client_binding_is_idempotent_and_replaces_subscription():
    invalidations = []
    callback = object()
    page = SimpleNamespace(
        _alarm_client=None,
        _refresh_future=None,
        _refresh_button=_ModeWidget(),
        _alarm_callback=callback,
        _invalidate_command_state=lambda: invalidations.append(True),
    )
    first = _Client()
    second = _Client()

    AlarmPage._bind_alarm_client(page, first)
    AlarmPage._bind_alarm_client(page, first)
    AlarmPage._bind_alarm_client(page, second)
    AlarmPage._bind_alarm_client(page, None)

    assert first.added == [callback]
    assert first.removed == [callback]
    assert second.added == [callback]
    assert second.removed == [callback]
    assert invalidations == [True, True, True]


def test_snapshot_acceptance_rejects_older_cached_and_queued_revisions():
    location = _location()
    current = _snapshot(location, revision=9)
    older = _snapshot(location, revision=8)
    latest = _snapshot(location, revision=10)
    client = _Client(latest)
    rendered = []
    page = SimpleNamespace(
        _alarm_client=client,
        _closed=False,
        _snapshot=current,
        _render_snapshot=rendered.append,
    )

    AlarmPage._accept_snapshot(page, older)
    AlarmPage._accept_snapshot(page, latest)

    assert rendered == [latest]
    assert page._snapshot is latest


def test_mode_submission_forwards_exact_location_revision_and_empty_bypass():
    location = _location(revision=17)
    client = _Client()
    refreshed = []
    page = SimpleNamespace(
        _command_pending=False,
        _view_active=True,
        _approval_ids={"home": "approved"},
        _alarm_client=client,
        _command_nonce=2,
        _pending_location_id=None,
        _location_ids=("home",),
        _location_selector=SimpleNamespace(set_sensitive=lambda _value: None),
        _refresh_mode_controls=refreshed.append,
    )

    AlarmPage._submit_mode(page, client, location, AlarmMode.AWAY, ())

    assert client.requests == [
        (
            "home",
            AlarmMode.AWAY,
            {"expected_revision": 17, "bypass_ids": (), "approval_id": "approved"},
        )
    ]
    assert page._command_pending is True
    assert page._pending_location_id == "home"
    assert refreshed == [location]


def test_future_done_callback_only_marshals_result_through_glib(monkeypatch):
    location = _location(revision=17)
    client = _Client()
    queued = []
    page = SimpleNamespace(
        _command_pending=False,
        _view_active=True,
        _approval_ids={"home": "approved"},
        _alarm_client=client,
        _command_nonce=0,
        _pending_location_id=None,
        _location_ids=("home",),
        _location_selector=SimpleNamespace(set_sensitive=lambda _value: None),
        _refresh_mode_controls=lambda _location: None,
        _finish_command_future=lambda *args: None,
    )
    monkeypatch.setattr(
        alarm_page_module.GLib,
        "idle_add",
        lambda callback, *args: queued.append((callback, args)),
    )

    AlarmPage._submit_mode(page, client, location, AlarmMode.HOME, ())
    submitted = client.last_future
    submitted.callback(submitted)

    assert len(queued) == 1
    callback, args = queued[0]
    assert callback is page._finish_command_future
    assert args[-1] is submitted


def test_bypass_resolution_is_scoped_to_security_panel_asset():
    sensor = _device(zid="front")
    other_asset_sensor = _device(zid="garage", asset_id="bridge-1")
    location = _location(devices=(sensor,))
    bridge = AlarmAssetSnapshot(
        location_id="home",
        asset_id="bridge-1",
        connection=AlarmConnectionStatus.ONLINE,
        inventory=AlarmInventoryStatus.COMPLETE,
        devices=(other_asset_sensor,),
    )
    location = AlarmLocationSnapshot(
        location_id=location.location_id,
        name=location.name,
        connection=location.connection,
        inventory=location.inventory,
        mode=location.mode,
        phase=location.phase,
        signal=location.signal,
        triggered=location.triggered,
        assets=(*location.assets, bridge),
        can_set_mode=True,
        revision=location.revision,
    )

    assert AlarmPage._resolve_bypass_devices(location, ("front",)) == (sensor,)
    assert AlarmPage._resolve_bypass_devices(location, ("garage",)) is None


def test_bypass_confirmation_submits_exact_backend_ids_and_revision():
    sensor = _device(zid="front")
    location = _location(revision=23, devices=(sensor,))
    snapshot = _snapshot(location)
    client = _Client(snapshot)
    submitted = []
    toasts = []
    page = SimpleNamespace(
        _alarm_client=client,
        _view_active=True,
        _approval_ids={"home": "approved"},
        _snapshot=snapshot,
        _selected_location_id="home",
        _submit_mode=lambda *args: submitted.append(args),
        _add_toast=toasts.append,
        _resolve_bypass_devices=AlarmPage._resolve_bypass_devices,
        _clear_command_pending=lambda: None,
    )

    AlarmPage._on_bypass_confirmed(
        page,
        object(),
        "bypass",
        client,
        "home",
        _location(revision=22, devices=(sensor,)).mode_review(AlarmMode.AWAY, ("front",)),
        AlarmMode.AWAY,
        ("front",),
        "approved",
    )

    assert submitted == [(client, location, AlarmMode.AWAY, ("front",))]
    assert toasts == []


def test_bypass_confirmation_refuses_changed_sensor_label():
    sensor = _device(zid="front")
    location = _location(revision=24, devices=(replace(sensor, name="Other door"),))
    snapshot = _snapshot(location)
    client = _Client(snapshot)
    submitted = []
    toasts = []
    page = SimpleNamespace(
        _alarm_client=client,
        _view_active=True,
        _approval_ids={"home": "approved"},
        _snapshot=snapshot,
        _selected_location_id="home",
        _submit_mode=lambda *args: submitted.append(args),
        _add_toast=toasts.append,
        _resolve_bypass_devices=AlarmPage._resolve_bypass_devices,
        _clear_command_pending=lambda: None,
    )

    AlarmPage._on_bypass_confirmed(
        page,
        object(),
        "bypass",
        client,
        "home",
        _location(revision=23, devices=(sensor,)).mode_review(AlarmMode.AWAY, ("front",)),
        AlarmMode.AWAY,
        ("front",),
        "approved",
    )

    assert submitted == []
    assert toasts == ["Alarm status changed. Review faulted sensors before trying again."]


def test_timeout_unknown_has_a_dedicated_non_retry_path():
    result = AlarmCommandResult(
        status=AlarmCommandStatus.TIMEOUT_UNKNOWN,
        location_id="home",
        requested_mode=AlarmMode.AWAY,
    )
    future = _Future(result)
    client = object()
    calls = []
    page = SimpleNamespace(
        _closed=False,
        _alarm_client=client,
        _command_nonce=6,
        _clear_command_pending=lambda: calls.append("clear"),
        refresh=lambda: calls.append("refresh"),
        _present_unknown_outcome=lambda: calls.append("unknown"),
        _add_toast=lambda message: calls.append(("toast", message)),
    )

    returned = AlarmPage._finish_command_future(
        page,
        client,
        6,
        "home",
        9,
        AlarmMode.AWAY,
        (),
        future,
    )

    assert returned == alarm_page_module.GLib.SOURCE_REMOVE
    assert calls == ["clear", "refresh", "unknown"]


def test_mode_dialog_from_another_selected_location_cannot_submit():
    location = _location()
    client = _Client(_snapshot(location))
    submitted = []
    page = SimpleNamespace(
        _alarm_client=client,
        _view_active=True,
        _selected_location_id="other",
        _approval_ids={"home": "approved"},
        _snapshot=_snapshot(location),
        _add_toast=lambda *_args: None,
        _submit_mode=lambda *args: submitted.append(args),
    )
    AlarmPage._on_mode_confirmed(
        page,
        None,
        "confirm",
        client,
        "home",
        location.mode_review(AlarmMode.AWAY),
        AlarmMode.AWAY,
        "approved",
    )
    assert submitted == []


@pytest.mark.parametrize("mode", ["all", "none"])
@pytest.mark.parametrize("signal,label", [("alarm.smoke", "Fire"), ("alarm.co", "Carbon monoxide")])
def test_sensor_alarms_precede_mode_in_both_views_and_notifications(mode, signal, label):
    from halo_gtk.alarm.events import AlarmEventReducer
    from halo_gtk.overview_state import security_summary
    from tests.test_alarm_store import DeviceInfoDocList, _device, _registered_store

    store, epoch = _registered_store(("base", "base_station_v1"))
    reducer = AlarmEventReducer()
    panel = _device("panel", "security-panel", mode=mode)

    def report(status):
        sensor = _device(
            "dual",
            "comp.bluejay.sensor_bluejay_wsc",
            components={
                key: {"alarmStatus": status if key == signal else "inactive"}
                for key in ("alarm.smoke", "alarm.co")
            },
        )
        return store.apply_message("location-1", DeviceInfoDocList("base", (panel, sensor)), epoch)

    active = report("active")
    assert reducer.update(active)[0].detail == label
    assert _location_state_title(active.locations[0]) == f"{label} alarm active"
    overview = security_summary(
        replace(active, locations=(*active.locations, _location())), signed_in=True
    )
    assert overview.severity == "error"
    assert overview.detail == "Home · Open Security for current details."
    unknown = report("unknown")
    assert not reducer.update(unknown)
    assert not unknown.locations[0].active_signals
    clear = report("inactive")
    assert reducer.update(clear)[0].kind == "alarm-cleared"
    assert security_summary(clear, signed_in=True).severity != "error"


@pytest.mark.parametrize("phase", [AlarmPhase.ENTRY_DELAY, AlarmPhase.EXIT_DELAY])
def test_transition_offers_only_permitted_disarm_and_rejects_stale_arming_clicks(phase):
    page = _mode_controls()
    location = _location(mode=AlarmMode.AWAY, phase=phase)
    page._alarm_client = SimpleNamespace()
    page._selected_location = lambda: location
    AlarmPage._refresh_mode_controls(page, location)
    assert page._mode_buttons[AlarmMode.DISARMED].sensitive
    assert not page._mode_buttons[AlarmMode.HOME].sensitive
    assert not page._mode_buttons[AlarmMode.AWAY].sensitive
    assert "delay" in page._command_status.label
    AlarmPage._on_mode_clicked(page, None, AlarmMode.HOME)
    assert not page._command_pending


def test_mode_dialog_survives_an_unrelated_sensor_change():
    reviewed = _location(mode=AlarmMode.AWAY, phase=AlarmPhase.ENTRY_DELAY)
    current = replace(reviewed, revision=reviewed.revision + 1)
    client = _Client(_snapshot(current))
    submitted = []
    page = SimpleNamespace(
        _alarm_client=client,
        _view_active=True,
        _selected_location_id="home",
        _approval_ids={"home": "approved"},
        _snapshot=_snapshot(current),
        _add_toast=lambda *_: None,
        _submit_mode=lambda *args: submitted.append(args),
    )
    AlarmPage._on_mode_confirmed(
        page,
        None,
        "confirm",
        client,
        "home",
        reviewed.mode_review(AlarmMode.DISARMED),
        AlarmMode.DISARMED,
        "approved",
    )
    assert submitted == [(client, current, AlarmMode.DISARMED, ())]


def test_mode_preflight_and_expiry_have_specific_reasons():
    for code in (
        "approval-expired",
        "approval-stale",
        "inventory-incomplete",
        "state-too-old",
        "refresh-timeout",
        "fresh-inventory-required",
        "busy",
    ):
        assert alarm_page_module._UNAVAILABLE_REASONS[code]


def test_alarm_controls_hide_only_for_lighting_locations():
    visibility = []
    label = SimpleNamespace(set_label=lambda *_: None)
    controls = SimpleNamespace(set_visible=visibility.append)
    page = SimpleNamespace(
        _alarm_client=None,
        _state_title=label,
        _state_detail=label,
        _mode_buttons_box=controls,
        _command_status_box=controls,
        _transition_label=SimpleNamespace(set_visible=lambda *_: None),
        _set_state_symbol=lambda *_: None,
        _refresh_mode_controls=lambda *_: None,
        _rebuild_device_groups=lambda *_: None,
    )
    home = _location()
    lighting = replace(home, assets=(replace(home.assets[0], kind="beams_bridge_v1", devices=()),))
    AlarmPage._render_location(page, lighting)
    AlarmPage._render_location(page, home)
    assert visibility == [False, False, True, True]


@pytest.mark.parametrize(
    "status",
    [
        AlarmOperationStatus.WAITING,
        AlarmOperationStatus.REPORTED_TARGET,
        AlarmOperationStatus.OUTCOME_UNKNOWN,
    ],
)
def test_current_alarm_reason_takes_priority_over_operation_status(status):
    page = _mode_controls()
    location = replace(
        _location(mode=AlarmMode.AWAY, phase=AlarmPhase.ALARMING, can_set_mode=False),
        command_unavailable_reason="active-alarm",
        operation=AlarmOperationSnapshot(1, AlarmMode.AWAY, status),
    )
    AlarmPage._refresh_mode_controls(page, location)
    assert "alarm is active" in page._command_status.label
    assert page._command_spinner.spinning == location.operation.active
    assert not any(button.sensitive for button in page._mode_buttons.values())


def test_entry_delay_takes_priority_over_previous_arming():
    page = _mode_controls()
    location = replace(
        _location(mode=AlarmMode.AWAY, phase=AlarmPhase.ENTRY_DELAY),
        operation=AlarmOperationSnapshot(1, AlarmMode.AWAY, AlarmOperationStatus.REPORTED_TARGET),
    )
    AlarmPage._refresh_mode_controls(page, location)
    assert "delay" in page._command_status.label


def test_switching_accounts_reenables_alarm_refresh():
    from unittest.mock import Mock

    old, new = _Client(), _Client()
    refresh = Mock()
    page = SimpleNamespace(
        _alarm_client=old,
        _alarm_callback=object(),
        _invalidate_command_state=lambda: None,
        _refresh_future=refresh,
        _refresh_button=_ModeWidget(),
        _closed=False,
    )
    page._refresh_button.set_sensitive(False)
    AlarmPage._bind_alarm_client(page, new)
    assert page._refresh_future is None and page._refresh_button.sensitive
    refresh.cancel.assert_called_once()
    assert not AlarmPage._finish_refresh(page, old, "home", refresh)


def test_forced_alarm_location_switch_retires_old_confirmation():
    from unittest.mock import Mock

    page = SimpleNamespace(
        _selected_location_id="gone",
        _location_model=Mock(),
        _location_selector=Mock(),
        _invalidate_command_state=Mock(),
    )
    AlarmPage._rebuild_location_selector(page, (_location(),))
    assert page._selected_location_id == "home"
    page._invalidate_command_state.assert_called_once()


def test_preflight_and_bypass_review_do_not_imply_a_mode_change_was_sent():
    sensor = _device(zid="front", faulted=TriState.ACTIVE)
    location = _location(devices=(sensor,))
    page = _mode_controls()
    client = _Client(_snapshot(location))
    client.prepare_alarm_mode = lambda *_: _Future()
    page._alarm_client = client
    page._snapshot = client.snapshot
    page._selected_location = lambda: location
    page._command_nonce = 0
    page._refresh_mode_controls = lambda loc: AlarmPage._refresh_mode_controls(page, loc)
    AlarmPage._on_mode_clicked(page, None, AlarmMode.AWAY)
    assert "Checking" in page._command_status.label
    preparing = AlarmOperationSnapshot(1, AlarmMode.AWAY, AlarmOperationStatus.PREPARING)
    page._refresh_mode_controls(replace(location, operation=preparing))
    assert "Checking" in page._command_status.label
    page._resolve_bypass_devices = AlarmPage._resolve_bypass_devices
    page._present_bypass_dialog = lambda *_: None
    result = AlarmCommandResult(
        AlarmCommandStatus.NEEDS_BYPASS, "home", AlarmMode.AWAY, bypass_ids=("front",)
    )
    AlarmPage._handle_bypass_required(
        page, client, result, location.mode_review(AlarmMode.AWAY), AlarmMode.AWAY, ()
    )
    assert "Review" in page._command_status.label
    assert not client.requests


def test_unknown_phase_has_no_disarmed_symbol_or_selected_mode():
    location = _location(phase=AlarmPhase.UNKNOWN, can_set_mode=False)
    page = _mode_controls()
    icons = []
    page._state_symbol = SimpleNamespace(set_from_icon_name=icons.append)
    page._set_semantic_class = lambda *_: None
    AlarmPage._set_state_symbol(page, location)
    AlarmPage._refresh_mode_controls(page, location)
    assert _location_state_title(location) == "Alarm status unknown"
    assert icons == ["dialog-question-symbolic"]
    assert all(not button.css_classes for button in page._mode_buttons.values())


@pytest.mark.parametrize(
    "locale, expected", [("en_US.UTF-8", "68.0 °F"), ("en_GB.UTF-8", "20.0 °C"), ("C", "20.0 °C")]
)
def test_sensor_temperature_uses_measurement_locale(monkeypatch, locale, expected):
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv("LC_MEASUREMENT", locale)
    sensor = replace(_device(), temperature_celsius=20)
    assert _device_state(sensor)[0] == expected
    assert expected in alarm_page_module._device_subtitle(sensor)
    assert sensor.temperature_celsius == 20


def test_no_submit_without_current_approval():
    client = _Client()
    page = _mode_controls()
    page._view_active = True
    page._alarm_client = client
    page._approval_ids = {}
    page._command_nonce = 0
    page._refresh_mode_controls = lambda *_: None
    AlarmPage._submit_mode(page, client, _location(), AlarmMode.HOME, ())
    assert not client.requests


@pytest.mark.parametrize("target", [AlarmMode.DISARMED, AlarmMode.HOME])
def test_preflight_rechecks_faults_only_for_arming(target):
    from halo_gtk.alarm.provider import AlarmModePreparation

    reviewed = _location(mode=AlarmMode.AWAY)
    panel = replace(reviewed.security_panel, faulted_device_ids=("front",), revision=5)
    current = replace(
        reviewed, assets=(replace(reviewed.assets[0], devices=(panel, _device("front"))),)
    )
    client = _Client(_snapshot(current))
    shown = []
    page = SimpleNamespace(
        _closed=False,
        _view_active=True,
        _alarm_client=client,
        _command_nonce=1,
        _selected_location_id="home",
        _clear_command_pending=lambda: None,
        _selected_location=lambda: current,
        _approval_ids={},
        refresh=lambda: None,
        _add_toast=lambda *_: None,
        _present_mode_confirmation=lambda *args: shown.append(args),
    )
    AlarmPage._finish_prepare_mode(
        page, client, "home", target, 1, _Future(AlarmModePreparation(reviewed, "approved"))
    )
    assert bool(shown) is (target is AlarmMode.DISARMED)


def test_snapshot_generation_change_retires_open_mode_approval():
    current = _snapshot(_location(), generation=7)
    latest = replace(current, generation=8)
    approvals = {"home": "approved"}
    page = SimpleNamespace(
        _alarm_client=_Client(latest),
        _closed=False,
        _snapshot=current,
        _render_snapshot=lambda *_: None,
        _invalidate_command_state=approvals.clear,
    )
    AlarmPage._accept_snapshot(page, latest)
    assert not approvals


@pytest.mark.parametrize("has_locations", [True, False])
def test_unexpected_alarm_address_is_visible_and_recovery_clears_it(has_locations):
    from unittest.mock import Mock

    page = Mock(spec=AlarmPage)
    page._selected_location_id = None
    page._service_banner = Mock()
    page._page_stack = Mock()
    page._selected_location.return_value = None
    page._empty_state_copy = AlarmPage._empty_state_copy.__get__(page)
    page._update_service_banner = AlarmPage._update_service_banner.__get__(page)
    snapshot = AlarmAccountSnapshot(
        status=AlarmServiceStatus.OFFLINE,
        locations=(_location(),) if has_locations else (),
        error_code="invalid-ticket-host",
    )
    AlarmPage._render_snapshot(page, snapshot)
    if has_locations:
        page._service_banner.set_revealed.assert_called_with(True)
        page._service_banner.set_title.assert_called_with(
            "Ring returned an unexpected Alarm address"
        )
    else:
        assert (
            page._set_status_page.call_args.args[0] == "Ring returned an unexpected Alarm address"
        )
    AlarmPage._render_snapshot(page, _snapshot(_location()))
    page._service_banner.set_revealed.assert_called_with(False)


@pytest.mark.parametrize("change", ["none", "arm", "offline", "epoch", "phase"])
def test_only_matching_prepared_disarm_can_reach_service_during_panel_repair(change):
    from halo_gtk.alarm.provider import AlarmModePreparation

    target = AlarmMode.HOME if change == "arm" else AlarmMode.DISARMED
    reviewed = _location(mode=AlarmMode.AWAY)
    panel = replace(
        reviewed.security_panel,
        stale=True,
        phase=AlarmPhase.ENTRY_DELAY if change == "phase" else reviewed.phase,
    )
    hub = replace(
        reviewed.assets[0],
        stale=True,
        inventory=AlarmInventoryStatus.STALE,
        devices=(panel,),
        connection=AlarmConnectionStatus.OFFLINE
        if change == "offline"
        else AlarmConnectionStatus.ONLINE,
        epoch=1 if change == "epoch" else reviewed.assets[0].epoch,
    )
    current = replace(
        reviewed,
        mode=AlarmMode.UNKNOWN,
        phase=AlarmPhase.UNKNOWN,
        assets=(hub,),
        can_set_mode=False,
        command_unavailable_reason="state-stale",
    )
    client = _Client(_snapshot(current))
    shown, submitted = [], []
    page = SimpleNamespace(
        _closed=False,
        _view_active=True,
        _alarm_client=client,
        _command_nonce=1,
        _selected_location_id="home",
        _clear_command_pending=lambda: None,
        _selected_location=lambda: current,
        _approval_ids={},
        refresh=lambda: None,
        _snapshot=_snapshot(current),
        _add_toast=lambda *_: None,
        _present_mode_confirmation=lambda *args: shown.append(args),
        _submit_mode=lambda *args: submitted.append(args),
    )
    AlarmPage._finish_prepare_mode(
        page, client, "home", target, 1, _Future(AlarmModePreparation(reviewed, "approved"))
    )
    # Also cover a frame arriving after the confirmation was already shown.
    page._approval_ids["home"] = "approved"
    AlarmPage._on_mode_confirmed(
        page, None, "confirm", client, "home", reviewed.mode_review(target), target, "approved"
    )
    assert bool(shown) is (change == "none")
    assert bool(submitted) is (change == "none")
