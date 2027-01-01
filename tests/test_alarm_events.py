from dataclasses import replace

from halo_gtk.alarm.events import AlarmEvent, AlarmEventBuffer, AlarmEventReducer
from halo_gtk.alarm.models import (
    AlarmAccountSnapshot,
    AlarmAssetSnapshot,
    AlarmDeviceKind,
    AlarmDeviceSnapshot,
    AlarmLocationSnapshot,
    AlarmMode,
    AlarmSignal,
    TriState,
)
from halo_gtk.alarm.models import (
    AlarmConnectionStatus as Connection,
)
from halo_gtk.alarm.models import (
    AlarmInventoryStatus as Inventory,
)


def snapshot(
    *,
    signal=AlarmSignal.NONE,
    contact=TriState.INACTIVE,
    complete=True,
    epoch=1,
    generation=1,
    online=True,
):
    panel = AlarmDeviceSnapshot(
        "home", "hub", "panel", kind=AlarmDeviceKind.SECURITY_PANEL, signal=signal, epoch=epoch
    )
    sensor = AlarmDeviceSnapshot(
        "home", "hub", "sensor", kind=AlarmDeviceKind.CONTACT_SENSOR, contact=contact, epoch=epoch
    )
    asset = AlarmAssetSnapshot(
        "home",
        "hub",
        connection=Connection.ONLINE if online else Connection.OFFLINE,
        stale=not online,
        devices=(panel, sensor),
        epoch=epoch,
    )
    location = AlarmLocationSnapshot(
        "home",
        "Private home",
        connection=Connection.ONLINE if online else Connection.OFFLINE,
        inventory=Inventory.COMPLETE if complete else Inventory.PARTIAL,
        assets=(asset,),
        mode=AlarmMode.DISARMED,
        epoch=epoch,
    )
    return AlarmAccountSnapshot(generation=generation, locations=(location,))


def test_initial_inventory_and_duplicate_are_silent():
    reducer = AlarmEventReducer()
    value = snapshot(contact=TriState.ACTIVE)
    assert reducer.update(value) == ()
    assert reducer.update(value) == ()


def test_transition_is_observation_not_remote_event_timestamp():
    reducer = AlarmEventReducer(clock=lambda: 12)
    reducer.update(snapshot())
    events = reducer.update(snapshot(contact=TriState.ACTIVE))
    assert len(events) == 1
    assert events[0].kind == "contact"
    assert events[0].detail == "Open"
    assert events[0].source == "Halo observation"
    assert events[0].observed_at == 12
    assert (events[0].asset_id, events[0].zid) == ("hub", "sensor")


def test_reconnect_rebaselines_routine_changes_without_clearing_critical_episode():
    reducer = AlarmEventReducer()
    assert reducer.update(snapshot(signal=AlarmSignal.FIRE))[0].critical
    reducer.update(snapshot(online=False, signal=AlarmSignal.FIRE))
    events = reducer.update(snapshot(epoch=2, signal=AlarmSignal.FIRE, contact=TriState.ACTIVE))
    assert [event.kind for event in events] == ["connection-restored"]
    assert reducer.update(snapshot(epoch=2, signal=AlarmSignal.FIRE))[-1].kind == "contact"


def test_critical_does_not_wait_for_optional_inventory():
    reducer = AlarmEventReducer()
    events = reducer.update(snapshot(signal=AlarmSignal.CARBON_MONOXIDE, complete=False))
    assert len(events) == 1
    assert events[0].critical
    assert events[0].detail == "Carbon monoxide"
    assert reducer.update(snapshot(signal=AlarmSignal.CARBON_MONOXIDE)) == ()


def test_unknown_does_not_clear_alarm_and_explicit_clear_allows_next_episode():
    reducer = AlarmEventReducer()
    reducer.update(snapshot(signal=AlarmSignal.FIRE))
    assert reducer.update(snapshot(signal=AlarmSignal.UNKNOWN)) == ()
    assert reducer.update(snapshot(signal=AlarmSignal.FIRE)) == ()
    cleared = reducer.update(snapshot())
    assert cleared[0].kind == "alarm-cleared"
    assert not cleared[0].critical
    assert reducer.update(snapshot(signal=AlarmSignal.FIRE))[0].critical


def test_different_critical_signal_is_not_deduplicated_as_previous_one():
    reducer = AlarmEventReducer()
    reducer.update(snapshot(signal=AlarmSignal.BURGLAR))
    event = reducer.update(snapshot(signal=AlarmSignal.FIRE))[0]
    assert event.critical and event.detail == "Fire"


def test_account_and_location_removal_clear_baselines():
    reducer = AlarmEventReducer()
    reducer.update(snapshot())
    assert reducer.update(snapshot(contact=TriState.ACTIVE, generation=2)) == ()
    reducer.update(AlarmAccountSnapshot(generation=2))
    assert reducer.update(snapshot(generation=2)) == ()


def test_queue_reserves_space_by_evicting_routine_before_critical():
    buffer = AlarmEventBuffer(capacity=2)
    routine = AlarmEvent(1, "home", "motion", "sensor", "Motion")
    fire = AlarmEvent(1, "home", "active-alarm", "alarm", "Fire", critical=True)
    buffer.put(routine)
    buffer.put(replace(routine, location_id="other"))
    buffer.put(fire)
    buffer.put(replace(fire, detail="Fire and CO"))
    events, suppressed = buffer.drain()
    assert len(events) == 2 and suppressed == 1
    assert events[-1].critical and events[-1].detail == "Fire and CO"
    assert buffer.drain() == ((), 0)


def test_revoke_removes_queued_sensitive_targets():
    buffer = AlarmEventBuffer()
    buffer.put(AlarmEvent(1, "home", "mode", "mode", "Mode", location_name="Private"))
    buffer.revoke("home")
    assert buffer.drain() == ((), 0)


def test_new_critical_supersedes_queued_clear_at_same_location():
    reducer, buffer = AlarmEventReducer(), AlarmEventBuffer()
    for signal in (AlarmSignal.FIRE, AlarmSignal.NONE, AlarmSignal.CARBON_MONOXIDE):
        for event in reducer.update(snapshot(signal=signal)):
            buffer.put(event)
    events, suppressed = buffer.drain()
    assert [(event.kind, event.detail) for event in events] == [("active-alarm", "Carbon monoxide")]
    assert suppressed == 0


def test_critical_then_explicit_clear_is_preserved_without_new_active_signal():
    reducer, buffer = AlarmEventReducer(), AlarmEventBuffer()
    for signal in (AlarmSignal.FIRE, AlarmSignal.NONE):
        for event in reducer.update(snapshot(signal=signal)):
            buffer.put(event)
    events, suppressed = buffer.drain()
    assert [event.kind for event in events] == ["active-alarm", "alarm-cleared"]
    assert suppressed == 0


def test_new_critical_does_not_remove_another_locations_queued_clear():
    buffer = AlarmEventBuffer()
    clear = AlarmEvent(1, "other", "alarm-cleared", "alarm", "Cleared")
    buffer.put(clear)
    buffer.put(AlarmEvent(1, "home", "active-alarm", "alarm", "Fire", critical=True))
    assert buffer.drain()[0][0] == clear


def test_stale_device_cannot_announce_new_critical_or_clear_previous_episode():
    reducer = AlarmEventReducer()
    active = snapshot(signal=AlarmSignal.FIRE)
    reducer.update(active)
    location = active.locations[0]
    asset = location.assets[0]
    stale_panel = replace(asset.devices[0], stale=True, signal=AlarmSignal.NONE)
    stale = replace(
        active,
        locations=(
            replace(location, assets=(replace(asset, devices=(stale_panel, *asset.devices[1:])),)),
        ),
    )
    assert reducer.update(stale) == ()
    assert reducer.update(active) == ()
    fresh = AlarmEventReducer()
    stale_fire = replace(stale_panel, signal=AlarmSignal.FIRE)
    stale = replace(
        active,
        locations=(
            replace(location, assets=(replace(asset, devices=(stale_fire, *asset.devices[1:])),)),
        ),
    )
    assert fresh.update(stale) == ()


def test_explicit_uncategorized_active_panel_alarm_produces_generic_critical():
    from halo_gtk.alarm.models import AlarmPhase

    value = snapshot(signal=AlarmSignal.UNKNOWN, complete=False)
    location = value.locations[0]
    asset = location.assets[0]
    panel = replace(asset.devices[0], phase=AlarmPhase.ALARMING)
    value = replace(
        value,
        locations=(
            replace(location, assets=(replace(asset, devices=(panel, *asset.devices[1:])),)),
        ),
    )
    reducer = AlarmEventReducer()
    events = reducer.update(value)
    assert len(events) == 1 and events[0].critical
    assert events[0].detail == "Alarm type unknown"
    assert reducer.update(value) == ()


def test_reconnect_buffer_matches_latest_health_even_before_gtk_drains():
    reducer, buffer = AlarmEventReducer(), AlarmEventBuffer()
    for online in (True, False, True, False):
        for event in reducer.update(snapshot(online=online)):
            buffer.put(event)
    assert [event.kind for event in buffer.drain()[0]] == ["connection-lost"]


def test_unknown_older_episode_is_separate_from_current_emergency():
    reducer = AlarmEventReducer()
    reducer.update(snapshot(signal=AlarmSignal.FIRE))
    value = snapshot(signal=AlarmSignal.UNKNOWN)
    location = value.locations[0]
    asset = location.assets[0]
    co = replace(
        asset.devices[1], kind=AlarmDeviceKind.CO_ALARM, signal=AlarmSignal.CARBON_MONOXIDE
    )
    now = replace(asset, devices=(asset.devices[0], co))
    current = replace(value, locations=(replace(location, assets=(now,)),))
    (event,) = reducer.update(current)
    assert event.detail == "Carbon monoxide. Earlier reports unconfirmed: Fire"
    assert not reducer.update(current)
    cleared_co = replace(co, signal=AlarmSignal.NONE)
    next_asset = replace(now, devices=(asset.devices[0], cleared_co))
    assert not reducer.update(replace(value, locations=(replace(location, assets=(next_asset,)),)))
    assert reducer.update(snapshot())[0].kind == "alarm-cleared"


def test_loss_of_optional_bridge_does_not_drop_or_replay_hub_changes():
    from tests.test_alarm_store import (
        AssetSessionInfo,
        DeviceInfoDocList,
        DeviceInfoDocUpdate,
        SessionInfo,
        _device,
        _registered_store,
    )

    reducer = AlarmEventReducer()
    store, epoch = _registered_store(("base", "base_station_v1"), ("bridge", "beams_bridge_v1"))

    def events(message):
        return [
            event.kind
            for event in reducer.update(store.apply_message("location-1", message, epoch))
        ]

    def bridge(connection):
        return SessionInfo((AssetSessionInfo("bridge", connection, "beams_bridge_v1"),))

    panel = _device("panel", "security-panel", mode="none")
    contact = _device("contact", "sensor.contact", faulted=False)
    opened = _device("contact", "sensor.contact", faulted=True)
    assert events(DeviceInfoDocList("bridge", ())) == []
    assert events(DeviceInfoDocList("base", (panel, contact))) == []
    assert events(bridge(Connection.OFFLINE)) == ["connection-lost"]
    assert events(DeviceInfoDocUpdate("base", (opened,))) == ["contact"]
    assert events(bridge(Connection.ONLINE)) == []
    assert events(DeviceInfoDocList("bridge", ())) == ["connection-restored"]
    assert events(DeviceInfoDocUpdate("base", (opened,))) == []


def test_cellular_panel_does_not_mask_fresh_alarm_from_separate_online_hub():
    value = snapshot(signal=AlarmSignal.FIRE)
    location = value.locations[0]
    panel = replace(location.assets[0], connection=Connection.CELLULAR_BACKUP, stale=True)
    co = replace(
        panel.devices[1],
        asset_id="other",
        kind=AlarmDeviceKind.CO_ALARM,
        signal=AlarmSignal.CARBON_MONOXIDE,
    )
    other = replace(location.assets[0], asset_id="other", devices=(co,))
    location = replace(
        location,
        connection=Connection.CELLULAR_BACKUP,
        inventory=Inventory.PARTIAL,
        assets=(panel, other),
    )
    assert location.active_signals == {AlarmSignal.CARBON_MONOXIDE}
    (event,) = AlarmEventReducer().update(replace(value, locations=(location,)))
    assert event.critical and event.detail == "Carbon monoxide"
    panel = replace(
        panel, devices=(replace(panel.devices[0], live_signal=AlarmSignal.FIRE), *panel.devices[1:])
    )
    location = replace(location, assets=(panel, other))
    assert location.active_signals == {AlarmSignal.FIRE, AlarmSignal.CARBON_MONOXIDE}
    (event,) = AlarmEventReducer().update(replace(value, locations=(location,)))
    assert event.critical and "Fire" in event.detail and "Carbon monoxide" in event.detail
