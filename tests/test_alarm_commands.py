"""Safety and confirmation tests for Ring Alarm mode commands."""

import asyncio
from contextlib import contextmanager, nullcontext
from itertools import count

import pytest

from halo_gtk.alarm.models import (
    AlarmAssetSnapshot,
    AlarmCapability,
    AlarmDeviceKind,
    AlarmDeviceSnapshot,
    AlarmLocationSnapshot,
    AlarmMode,
    AlarmPhase,
    AlarmWriteAuthorization,
)
from halo_gtk.alarm.protocol import DeviceDocument, DeviceInfoDocList, DeviceInfoDocUpdate
from halo_gtk.alarm.provider import (
    AlarmCommandStatus,
    AlarmCommandSupersededError,
    AlarmLocationSeed,
)
from halo_gtk.alarm.service import RingAlarmService
from halo_gtk.alarm.transport import AlarmTicketAsset, AlarmTransportError, RejectedFrame


def _panel(
    mode="none",
    *,
    alarm_state=None,
    faulted_devices=None,
    transition_deadline=None,
):
    data = {
        "zid": "panel-1",
        "name": "Security Panel",
        "deviceType": "security-panel",
        "mode": mode,
    }
    if alarm_state is not None or faulted_devices is not None:
        data["alarmInfo"] = {}
        if alarm_state is not None:
            data["alarmInfo"]["state"] = alarm_state
        if faulted_devices is not None:
            data["alarmInfo"]["faultedDevices"] = list(faulted_devices)
    if transition_deadline is not None:
        data["transitionDelayEndTimestamp"] = transition_deadline
    return DeviceDocument(zid="panel-1", data=data)


def _contact(*, faulted):
    return DeviceDocument(
        zid="contact-1",
        data={
            "zid": "contact-1",
            "name": "Entry Sensor",
            "deviceType": "sensor.contact",
            "faulted": faulted,
        },
    )


def _foreign_zid_collision(*, mode="none", faulted=False):
    return DeviceDocument(
        zid="panel-1",
        data={
            "zid": "panel-1",
            "name": "Foreign Sensor",
            "deviceType": "sensor.contact",
            "mode": mode,
            "faulted": faulted,
        },
    )


async def _wait_until(predicate, timeout=1.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition was not reached")
        await asyncio.sleep(0.001)


class _Gateway:
    async def request_json(self, _url, **_kwargs):
        raise AssertionError("fake transport does not use REST")


class _CommandTransport:
    def __init__(self, documents, *, send_behavior="confirm"):
        self.has_foreign_collision = send_behavior in {
            "foreign-confirm",
            "reconcile-foreign-collision",
        }
        self.assets = (
            (
                AlarmTicketAsset("aaa-bridge", "beams_bridge_v1", "online"),
                AlarmTicketAsset("asset-1", "base_station_v1", "online"),
            )
            if self.has_foreign_collision
            else (AlarmTicketAsset("asset-1", "base_station_v1", "online"),)
        )
        self.documents = tuple(documents)
        self.send_behavior = send_behavior
        self.connected = False
        self.closed = False
        self.send_calls = []
        self.inventory_requests = []
        self.on_message = None
        self.epoch = 0
        self.send_started = asyncio.Event()

    async def connect_once(self, *, epoch, stop_event, on_open, on_message):
        self.connected = True
        self.epoch = epoch
        self.on_message = on_message
        try:
            await on_open(self.assets)
            await on_message(DeviceInfoDocList("asset-1", self.documents))
            if self.has_foreign_collision:
                await on_message(DeviceInfoDocList("aaa-bridge", (_foreign_zid_collision(),)))
            await stop_event.wait()
        finally:
            self.connected = False

    async def send_mode(
        self,
        asset_id,
        panel_zid,
        mode,
        *,
        epoch,
        bypass_ids=(),
        admission=None,
    ):
        with admission() if admission is not None else nullcontext():
            await self._send_mode(asset_id, panel_zid, mode, epoch=epoch, bypass_ids=bypass_ids)

    async def _send_mode(self, asset_id, panel_zid, mode, *, epoch, bypass_ids=()):
        self.send_started.set()
        self.send_calls.append((asset_id, panel_zid, mode, epoch, bypass_ids))
        if self.send_behavior == "block":
            await asyncio.Event().wait()
        if self.send_behavior == "error":
            raise AlarmTransportError("websocket-send-failed")
        if self.send_behavior == "permission-error":
            raise AlarmTransportError("permission-denied")
        if self.send_behavior == "send-timeout-error":
            raise AlarmTransportError("websocket-send-timeout")
        if self.send_behavior == "unrelated":
            await self.on_message(DeviceInfoDocUpdate("asset-1", (_panel("none"),)))
            return
        if self.send_behavior == "foreign-confirm":
            raw_mode = {
                AlarmMode.DISARMED: "none",
                AlarmMode.HOME: "some",
                AlarmMode.AWAY: "all",
            }[mode]
            await self.on_message(
                DeviceInfoDocUpdate(
                    "aaa-bridge",
                    (_foreign_zid_collision(mode=raw_mode, faulted=True),),
                )
            )
            return
        if self.send_behavior == "confirm":
            raw_mode = {
                AlarmMode.DISARMED: "none",
                AlarmMode.HOME: "some",
                AlarmMode.AWAY: "all",
            }[mode]
            # Deliver before send_mode returns. The waiter must already exist.
            await self.on_message(DeviceInfoDocUpdate("asset-1", (_panel(raw_mode),)))

    async def request_inventory(self, asset_id, *, epoch, admission=None):
        with admission() if admission is not None else nullcontext():
            pass
        self.inventory_requests.append((asset_id, epoch))
        if admission is not None and not self.send_calls:
            await self.on_message(DeviceInfoDocList(asset_id, self.documents))
            return
        if self.send_behavior == "reconcile-unrelated":
            await self.on_message(DeviceInfoDocUpdate("asset-1", (_contact(faulted=True),)))
        if self.send_behavior == "reconcile-foreign-collision":
            await self.on_message(
                DeviceInfoDocUpdate(
                    "aaa-bridge",
                    (_foreign_zid_collision(mode="all", faulted=True),),
                )
            )

    async def close(self):
        self.closed = True
        self.connected = False


async def _start_service(documents, *, send_behavior="confirm", **service_kwargs):
    transport = _CommandTransport(documents, send_behavior=send_behavior)
    service = RingAlarmService(
        _Gateway(),
        (
            AlarmLocationSeed(
                "location-1",
                write_authorization=service_kwargs.pop(
                    "write_authorization",
                    AlarmWriteAuthorization.ALLOWED,
                ),
            ),
        ),
        lambda _snapshot: None,
        transport_factory=lambda _request, _seed: transport,
        command_timeout=service_kwargs.pop("command_timeout", 0.02),
        reconcile_timeout=service_kwargs.pop("reconcile_timeout", 0),
        stable_connection_time=0,
        poll_interval=0.001,
        **service_kwargs,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(service.run(stop))
    await _wait_until(
        lambda: (
            (location := service.snapshot.find_location("location-1")) is not None
            and bool(location.devices)
        )
    )
    return service, transport, stop, task


async def _stop(stop, task):
    stop.set()
    await task


@pytest.mark.asyncio
async def test_waiter_is_registered_before_send_and_confirms_exact_target_update():
    service, transport, stop, task = await _start_service((_panel(),))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.HOME,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.CONFIRMED
    assert result.confirmed_mode is AlarmMode.HOME
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_already_target_is_confirmed_without_sending():
    service, transport, stop, task = await _start_service((_panel("some"),))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.HOME,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.CONFIRMED
    assert result.code == "already-set"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_unrelated_panel_update_does_not_confirm_and_command_is_never_retried():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="unrelated",
        command_timeout=0.005,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
    assert len(transport.send_calls) == 1
    assert transport.inventory_requests == [("asset-1", 1)]
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_same_zid_update_from_foreign_asset_does_not_confirm_command():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="foreign-confirm",
        command_timeout=0.005,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_ambiguous_reconcile_ignores_unrelated_sensor_revision():
    service, transport, stop, task = await _start_service(
        (_panel(), _contact(faulted=False)),
        send_behavior="reconcile-unrelated",
        command_timeout=0.005,
        reconcile_timeout=0.1,
    )
    location = service.snapshot.find_location("location-1")
    command = asyncio.create_task(
        service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=location.revision,
        )
    )

    await _wait_until(lambda: bool(transport.inventory_requests))
    await asyncio.sleep(0.005)
    assert command.done() is False

    await transport.on_message(DeviceInfoDocUpdate("asset-1", (_panel("all"),)))
    result = await command
    assert result.status is AlarmCommandStatus.CONFIRMED
    assert result.code == "confirmed-after-reconcile"
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_ambiguous_reconcile_uses_panel_asset_when_zids_collide():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="reconcile-foreign-collision",
        command_timeout=0.005,
        reconcile_timeout=0.1,
    )
    location = service.snapshot.find_location("location-1")
    command = asyncio.create_task(
        service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=location.revision,
        )
    )

    await _wait_until(lambda: bool(transport.inventory_requests))
    await asyncio.sleep(0.005)
    assert command.done() is False

    await transport.on_message(DeviceInfoDocUpdate("asset-1", (_panel("all"),)))
    result = await command
    assert result.status is AlarmCommandStatus.CONFIRMED
    assert result.code == "confirmed-after-reconcile"
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_send_failure_is_ambiguous_and_not_replayed():
    service, transport, stop, task = await _start_service((_panel(),), send_behavior="error")
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
    assert result.code == "websocket-send-failed"
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_send_timeout_is_ambiguous_without_retry_and_releases_admission():
    admission_held = False

    @contextmanager
    def admission():
        nonlocal admission_held
        admission_held = True
        try:
            yield
        finally:
            admission_held = False

    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="send-timeout-error",
        command_admission=admission,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
    assert result.code == "websocket-send-timeout"
    assert admission_held is False
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_transport_permission_text_is_not_claimed_as_permission_denied():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="permission-error",
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
    assert result.code == "permission-denied"
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_stale_revision_is_rejected_before_send():
    service, transport, stop, task = await _start_service((_panel(),))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision - 1,
    )

    assert result.status is AlarmCommandStatus.STALE_REVISION
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_faulted_sensor_requires_exact_explicit_revision_checked_bypass():
    service, transport, stop, task = await _start_service((_panel(), _contact(faulted=True)))
    location = service.snapshot.find_location("location-1")

    needs_bypass = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )
    assert needs_bypass.status is AlarmCommandStatus.NEEDS_BYPASS
    assert needs_bypass.bypass_ids == ("contact-1",)
    assert transport.send_calls == []

    confirmed = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
        bypass_zids=needs_bypass.bypass_ids,
    )
    assert confirmed.status is AlarmCommandStatus.CONFIRMED
    assert transport.send_calls[0][-1] == ("contact-1",)
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_more_than_wire_limit_bypass_ids_are_rejected_without_send():
    service, transport, stop, task = await _start_service((_panel(),))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
        bypass_zids=tuple(f"sensor-{index}" for index in range(257)),
    )

    assert result.status is AlarmCommandStatus.NEEDS_BYPASS
    assert result.code == "invalid-bypass-set"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("bypass_zids", ["contact-1", (str(index) for index in count())])
async def test_invalid_or_unbounded_bypass_iterables_are_consumed_safely(bypass_zids):
    service, transport, stop, task = await _start_service((_panel(),))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
        bypass_zids=bypass_zids,
    )

    assert result.status is AlarmCommandStatus.NEEDS_BYPASS
    assert result.code == "invalid-bypass-set"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_authoritative_fault_list_over_wire_limit_is_read_only():
    service, transport, stop, task = await _start_service(
        (
            _panel(
                alarm_state="none",
                faulted_devices=tuple(f"sensor-{index}" for index in range(257)),
            ),
        )
    )
    location = service.snapshot.find_location("location-1")
    assert location.can_set_mode is False
    assert location.command_unavailable_reason == "faulted-device-list-invalid"

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "faulted-device-list-invalid"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_panel_fault_list_is_authoritative_for_bypass_requirement():
    service, transport, stop, task = await _start_service(
        (
            _panel(alarm_state="none", faulted_devices=("contact-1",)),
            _contact(faulted=False),
        )
    )
    location = service.snapshot.find_location("location-1")

    needs_bypass = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )
    assert needs_bypass.status is AlarmCommandStatus.NEEDS_BYPASS
    assert needs_bypass.bypass_ids == ("contact-1",)
    assert transport.send_calls == []

    confirmed = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
        bypass_zids=needs_bypass.bypass_ids,
    )
    assert confirmed.status is AlarmCommandStatus.CONFIRMED
    assert transport.send_calls[0][-1] == ("contact-1",)
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_panel_fault_list_cannot_bypass_unknown_or_unsafe_device():
    service, transport, stop, task = await _start_service(
        (_panel(alarm_state="none", faulted_devices=("missing-device",)),)
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "faulted-device-unresolved"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("authoritative", [True, False])
async def test_unknown_bypass_capable_kind_is_never_sent_as_bypass(authoritative):
    unknown = DeviceDocument(
        zid="future-1",
        data={
            "zid": "future-1",
            "deviceType": "vendor.future-sensor",
            "faulted": True,
            "bypassStatus": "not-bypassed",
        },
    )
    service, transport, stop, task = await _start_service(
        (
            _panel(
                alarm_state="none",
                faulted_devices=("future-1",) if authoritative else None,
            ),
            unknown,
        )
    )
    location = service.snapshot.find_location("location-1")
    assert location.can_set_mode is False
    assert location.command_unavailable_reason == "faulted-device-unresolved"

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "faulted-device-unresolved"
    assert transport.send_calls == []
    await _stop(stop, task)


def test_panel_fault_list_cannot_match_same_zid_from_foreign_asset():
    panel = AlarmDeviceSnapshot(
        "location-1",
        "panel-asset",
        "panel-1",
        kind=AlarmDeviceKind.SECURITY_PANEL,
        faulted_device_ids=("collision",),
    )
    foreign = AlarmDeviceSnapshot(
        "location-1",
        "bridge-asset",
        "collision",
        kind=AlarmDeviceKind.CONTACT_SENSOR,
        capabilities=frozenset({AlarmCapability.BYPASS}),
    )
    location = AlarmLocationSnapshot(
        "location-1",
        assets=(
            AlarmAssetSnapshot("location-1", "panel-asset", devices=(panel,)),
            AlarmAssetSnapshot("location-1", "bridge-asset", devices=(foreign,)),
        ),
    )
    assert location.faulted_bypass_ids() is None


@pytest.mark.asyncio
async def test_active_inferred_life_safety_device_blocks_all_mode_sends():
    active_smoke = DeviceDocument(
        zid="future-alarm",
        data={
            "zid": "future-alarm",
            "deviceType": "vendor.future-life-safety",
            "components": {
                "alarm.smoke": {"alarmStatus": "active"},
                "alarm.co": {"alarmStatus": "inactive"},
            },
        },
    )
    service, transport, stop, task = await _start_service((_panel(), active_smoke))
    location = service.snapshot.find_location("location-1")
    assert location.can_set_mode is False
    assert location.command_unavailable_reason == "life-safety-active"

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "life-safety-active"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_active_alarm_is_read_only_even_with_fresh_complete_inventory():
    service, transport, stop, task = await _start_service((_panel(alarm_state="burglar-alarm"),))
    location = service.snapshot.find_location("location-1")
    assert location.phase is AlarmPhase.ALARMING

    result = await service.request_mode(
        "location-1",
        AlarmMode.DISARMED,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "active-alarm"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_future_panel_state_is_read_only_and_not_reported_inactive():
    service, transport, stop, task = await _start_service(
        (_panel(alarm_state="future-alarm-state"),)
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "panel-state-unknown"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_multiple_panels_are_never_selected_for_command():
    second_panel = DeviceDocument(
        zid="panel-2",
        data={
            "zid": "panel-2",
            "name": "Second Security Panel",
            "deviceType": "security-panel",
            "mode": "none",
        },
    )
    service, transport, stop, task = await _start_service((_panel(), second_panel))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "multiple-panels"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_unknown_write_authorization_never_reaches_transport():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        write_authorization=AlarmWriteAuthorization.UNKNOWN,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "authorization-unknown"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_explicit_denied_authorization_returns_permission_denied():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        write_authorization=AlarmWriteAuthorization.DENIED,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.PERMISSION_DENIED
    assert result.code == "authorization-denied"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "panel",
    [
        _panel("all", alarm_state="entry-delay"),
        _panel("some", transition_deadline=1_900_000_000_000),
    ],
)
async def test_disarm_is_allowed_during_recognized_transition(panel):
    service, transport, stop, task = await _start_service((panel,))
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.DISARMED,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.CONFIRMED
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_arm_is_rejected_during_recognized_transition():
    service, transport, stop, task = await _start_service(
        (_panel("all", alarm_state="entry-delay"),)
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.HOME,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.UNAVAILABLE
    assert result.code == "transition-in-progress"
    assert transport.send_calls == []
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_send_boundary_rejection_is_superseded_without_sending():
    @contextmanager
    def reject_replaced_client():
        raise AlarmCommandSupersededError("client-replaced")
        yield

    service, transport, stop, task = await _start_service(
        (_panel(),),
        command_admission=reject_replaced_client,
    )
    location = service.snapshot.find_location("location-1")

    result = await service.request_mode(
        "location-1",
        AlarmMode.AWAY,
        expected_revision=location.revision,
    )

    assert result.status is AlarmCommandStatus.SUPERSEDED
    assert result.code == "session-superseded"
    assert transport.send_calls == []
    assert service._pending == {}
    await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [True, False])
async def test_queued_send_rechecks_revision_and_cannot_confirm_before_admission(
    monkeypatch, published
):
    service, transport, stop, task = await _start_service((_panel(), _contact(faulted=False)))
    queued = asyncio.Event()
    release = asyncio.Event()
    real_send = transport.send_mode

    async def delayed_send(*args, **kwargs):
        queued.set()
        await release.wait()
        await real_send(*args, **kwargs)

    monkeypatch.setattr(transport, "send_mode", delayed_send)
    location = service.snapshot.find_location("location-1")
    command = asyncio.create_task(
        service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=location.revision,
        )
    )
    try:
        await queued.wait()
        update = DeviceInfoDocUpdate("asset-1", (_panel("all"),))
        if published:
            await transport.on_message(update)
        else:
            # State can change before the receive callback publishes its UI
            # snapshot, e.g. while it awaits another asset's inventory request.
            service._store.apply_message("location-1", update, transport.epoch)
        pending = service._pending["location-1"]
        assert not pending.armed
        assert not pending.future.done()
        release.set()
        result = await command

        assert result.status is AlarmCommandStatus.STALE_REVISION
        assert result.code == "revision-mismatch"
        assert transport.send_calls == []
        assert service._pending == {}
    finally:
        command.cancel()
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_cancellation_during_blocked_send_removes_pending_waiter():
    service, transport, stop, task = await _start_service(
        (_panel(),),
        send_behavior="block",
    )
    location = service.snapshot.find_location("location-1")
    command = asyncio.create_task(
        service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=location.revision,
        )
    )
    await transport.send_started.wait()

    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command

    assert service._pending == {}
    assert len(transport.send_calls) == 1
    await _stop(stop, task)


@pytest.mark.asyncio
async def test_service_owned_pending_status_survives_view_and_rejects_busy_without_queue():
    service, transport, stop, task = await _start_service((_panel(),), send_behavior="block")
    try:
        location = service.snapshot.locations[0]
        prepared = await service.prepare_mode("location-1")
        first = asyncio.create_task(
            service.request_mode(
                "location-1",
                AlarmMode.HOME,
                expected_revision=location.revision,
                approval_id=prepared.approval_id,
            )
        )
        await transport.send_started.wait()
        operation = service.snapshot.locations[0].operation
        assert operation.active
        assert operation.status.value == "waiting"
        second = await service.request_mode(
            "location-1", AlarmMode.AWAY, expected_revision=location.revision
        )
        assert second.status is AlarmCommandStatus.BUSY
        assert service.snapshot.locations[0].operation == operation
        assert len(transport.send_calls) == 1
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert service.snapshot.locations[0].operation.status.value == "outcome-unknown"
        assert not service.snapshot.locations[0].operation.active
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_prepared_approval_expires_even_after_identical_inventory_refresh():
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel(),), monotonic_clock=lambda: now[0]
    )
    try:
        prepared = await service.prepare_mode("location-1")
        now[0] += 61
        await transport.on_message(DeviceInfoDocList("asset-1", (_panel(),)))
        result = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert result.code == "approval-expired"
        assert not transport.send_calls
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_freshness_is_rechecked_at_socket_admission_after_queue_wait():
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel(),), monotonic_clock=lambda: now[0]
    )
    original = transport.send_mode

    async def delayed(*args, **kwargs):
        now[0] += 31
        await original(*args, **kwargs)

    transport.send_mode = delayed
    try:
        prepared = await service.prepare_mode("location-1")
        result = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert result.code == "state-too-old"
        assert not transport.send_calls
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_bypass_review_reuses_same_prepared_token_without_implicit_retry():
    service, transport, stop, task = await _start_service((_panel(), _contact(faulted=True)))
    try:
        prepared = await service.prepare_mode("location-1")
        first = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert first.status is AlarmCommandStatus.NEEDS_BYPASS
        assert not transport.send_calls
        result = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
            bypass_zids=first.bypass_ids,
        )
        assert result.confirmed
        assert len(transport.send_calls) == 1
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_unknown_outcome_is_terminal_but_requires_new_authoritative_read_and_approval():
    service, transport, stop, task = await _start_service((_panel(),), send_behavior="error")
    try:
        prepared = await service.prepare_mode("location-1")
        first = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert first.status is AlarmCommandStatus.TIMEOUT_UNKNOWN
        assert not service.snapshot.locations[0].operation.active
        denied = await service.request_mode(
            "location-1", AlarmMode.HOME, expected_revision=prepared.location.revision
        )
        assert denied.code == "fresh-inventory-required"
        assert len(transport.send_calls) == 1

        async def reply_inventory(asset_id, *, epoch, admission=None):
            with admission() if admission is not None else nullcontext():
                pass
            await transport.on_message(DeviceInfoDocList(asset_id, (_panel(),)))

        transport.request_inventory = reply_inventory
        transport.send_behavior = "confirm"
        prepared_again = await service.prepare_mode("location-1")
        assert prepared_again.approval_id and prepared_again.approval_id != prepared.approval_id
        result = await service.request_mode(
            "location-1",
            AlarmMode.HOME,
            expected_revision=prepared_again.location.revision,
            approval_id=prepared_again.approval_id,
        )
        assert result.confirmed
        assert len(transport.send_calls) == 2
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_preflight_refreshes_old_evidence_without_sending_a_mode():
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel(),), monotonic_clock=lambda: now[0]
    )

    async def reply_inventory(asset_id, *, epoch, admission=None):
        with admission() if admission is not None else nullcontext():
            pass
        await transport.on_message(DeviceInfoDocList(asset_id, (_panel(),)))

    transport.request_inventory = reply_inventory
    try:
        now[0] += 31
        prepared = await service.prepare_mode("location-1")
        assert prepared.approval_id
        assert prepared.location.assets[0].inventory_monotonic == now[0]
        assert transport.send_calls == []
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", ["replacement", "new-epoch", "original"])
async def test_timeout_requires_mode_from_admitted_panel_and_epoch(readback):
    service, transport, stop, task = await _start_service(
        (_panel(),), send_behavior="silent", command_timeout=0.005, reconcile_timeout=0.05
    )
    location = service.snapshot.find_location("location-1")

    async def inventory(asset_id, *, epoch):
        transport.inventory_requests.append((asset_id, epoch))
        panel = _panel("all")
        if readback == "replacement":
            panel = DeviceDocument("replacement", {**panel.data, "zid": "replacement"})
        if readback == "new-epoch":
            runtime = service._runtimes["location-1"]
            runtime.epoch = service._store.begin_epoch("location-1")
            await service._location_opened(runtime, transport.assets)
        await transport.on_message(DeviceInfoDocList("asset-1", (panel,)))

    transport.request_inventory = inventory
    try:
        result = await service.request_mode(
            "location-1", AlarmMode.AWAY, expected_revision=location.revision
        )
        assert result.confirmed_mode is AlarmMode.AWAY
        assert result.confirmed is (readback == "original")
        assert result.code == (
            "confirmed-after-reconcile" if result.confirmed else "confirmation-timeout"
        )
        assert len(transport.send_calls) == 1
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("during_send", [False, True])
@pytest.mark.parametrize("mode,target", [("all", AlarmMode.DISARMED), ("none", AlarmMode.AWAY)])
async def test_review_ignores_unrelated_sensor_changes(mode, target, during_send):
    panel = _panel(mode, alarm_state="entry-delay" if mode == "all" else None)
    service, transport, stop, task = await _start_service((panel, _contact(faulted=False)))
    try:
        prepared = await service.prepare_mode("location-1")
        update = DeviceInfoDocUpdate(
            "asset-1",
            (DeviceDocument(zid="contact-1", data={"zid": "contact-1", "batteryLevel": 30}),),
        )
        if during_send:
            original = transport.send_mode

            async def delayed(*args, **kwargs):
                await transport.on_message(update)
                await original(*args, **kwargs)

            transport.send_mode = delayed
        else:
            await transport.on_message(update)
        result = await service.request_mode(
            "location-1",
            target,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert result.confirmed
        assert len(transport.send_calls) == 1
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("update", [_panel("some"), _contact(faulted=True)])
async def test_review_still_rejects_changed_panel_or_new_bypass_at_admission(update):
    service, transport, stop, task = await _start_service((_panel(), _contact(faulted=False)))
    try:
        prepared = await service.prepare_mode("location-1")
        original = transport.send_mode

        async def delayed(*args, **kwargs):
            await transport.on_message(DeviceInfoDocUpdate("asset-1", (update,)))
            await original(*args, **kwargs)

        transport.send_mode = delayed
        result = await service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert not result.confirmed
        assert not transport.send_calls
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [31, 59, 61])
async def test_dialog_lifetime_is_independent_of_cached_panel_age(age):
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel(),), monotonic_clock=lambda: now[0]
    )
    try:
        now[0] += 29
        prepared = await service.prepare_mode("location-1")
        assert prepared.location.assets[0].inventory_monotonic == now[0]
        now[0] += age
        result = await service.request_mode(
            "location-1",
            AlarmMode.AWAY,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        if age > 60:
            assert result.code == "approval-expired"
            assert not transport.send_calls
            assert len(transport.inventory_requests) == 1
        else:
            assert result.confirmed
            assert len(transport.send_calls) == 1
            assert len(transport.inventory_requests) == 2
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["dialog", "renewal", "admission"])
@pytest.mark.parametrize("change", ["grow", "clear", "battery", "mode", "phase", "alarm"])
async def test_disarm_review_only_tracks_panel_and_authority(stage, change):
    now = [100.0]
    panel = _panel("all", alarm_state="entry-delay", faulted_devices=("contact-1",))
    panel = DeviceDocument(panel.zid, {**panel.data, "batteryLevel": 90})
    motion = DeviceDocument("motion", {"zid": "motion", "deviceType": "sensor.motion"})
    sensors = (_contact(faulted=False), motion)
    service, transport, stop, task = await _start_service(
        (panel, *sensors), monotonic_clock=lambda: now[0]
    )
    try:
        prepared = await service.prepare_mode("location-1")
        assert prepared.approval_id
        faults = {"grow": ("contact-1", "motion"), "clear": ()}.get(change, ("contact-1",))
        updated = _panel(
            "some" if change == "mode" else "all",
            alarm_state={"phase": "none", "alarm": "burglar-alarm"}.get(change, "entry-delay"),
            faulted_devices=faults,
        )
        updated = DeviceDocument(
            updated.zid, {**updated.data, "batteryLevel": 89 if change == "battery" else 90}
        )
        update = DeviceInfoDocUpdate("asset-1", (updated,))
        if stage == "renewal":
            now[0] += 59
            transport.documents = (updated, *sensors)
        elif stage == "admission":
            send = transport.send_mode

            async def delayed(*args, **kwargs):
                await transport.on_message(update)
                await send(*args, **kwargs)

            transport.send_mode = delayed
        else:
            await transport.on_message(update)
        result = await service.request_mode(
            "location-1",
            AlarmMode.DISARMED,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        allowed = change in {"grow", "clear", "battery"}
        assert result.confirmed is allowed
        assert len(transport.send_calls) == int(allowed)
        assert len(transport.inventory_requests) == (2 if stage == "renewal" else 1)
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("panel_list", [False, True])
@pytest.mark.parametrize("during_bypass", [False, True])
async def test_arming_approval_rejects_changed_fault_set(panel_list, during_bypass):
    def docs(faulted):
        faults = ("contact-1",) if faulted else ()
        return _panel(alarm_state="none", faulted_devices=faults if panel_list else None), _contact(
            faulted=faulted
        )

    service, transport, stop, task = await _start_service(docs(during_bypass))
    try:
        prepared = await service.prepare_mode("location-1")

        async def submit(bypass=()):
            return await service.request_mode(
                "location-1",
                AlarmMode.HOME,
                expected_revision=prepared.location.revision,
                approval_id=prepared.approval_id,
                bypass_zids=bypass,
            )

        if during_bypass:
            assert (await submit()).status is AlarmCommandStatus.NEEDS_BYPASS
        await transport.on_message(DeviceInfoDocUpdate("asset-1", docs(not during_bypass)))
        result = await submit(("contact-1",) if during_bypass else ())
        assert result.code == "approval-stale"
        assert not transport.send_calls
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("renamed", [True, False])
async def test_arming_review_tracks_bypass_identity_without_battery_telemetry(renamed):
    service, transport, stop, task = await _start_service((_panel(), _contact(faulted=True)))
    try:
        prepared = await service.prepare_mode("location-1")
        args = dict(expected_revision=prepared.location.revision, approval_id=prepared.approval_id)
        first = await service.request_mode("location-1", AlarmMode.AWAY, **args)
        assert first.status is AlarmCommandStatus.NEEDS_BYPASS
        update = {"name": "Different sensor"} if renamed else {"batteryLevel": 89}
        await transport.on_message(
            DeviceInfoDocUpdate(
                "asset-1", (DeviceDocument("contact-1", {"zid": "contact-1", **update}),)
            )
        )
        result = await service.request_mode(
            "location-1", AlarmMode.AWAY, bypass_zids=first.bypass_ids, **args
        )
        assert result.confirmed is (not renamed)
        assert len(transport.send_calls) == int(not renamed)
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "arm", "expired", "admission", "damage"])
async def test_entry_delay_preserves_fresh_disarm_on_panel_timeout(change):
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel("all", alarm_state="entry-delay"),),
        refresh_timeout=0.02,
        monotonic_clock=lambda: now[0],
    )

    async def silent_panel(asset_id, *, epoch, admission=None):
        with admission() if admission else nullcontext():
            transport.inventory_requests.append((asset_id, epoch))

    transport.request_inventory = silent_panel
    try:
        now[0] += 5
        prepared = await service.prepare_mode("location-1")
        assert prepared.approval_id
        assert prepared.location.assets[0].inventory_monotonic == 100.0
        assert len(transport.inventory_requests) == 1
        assert not transport.send_calls
        if change == "expired":
            now[0] += 61
        elif change == "admission":
            send = transport.send_mode

            async def delayed(*args, **kwargs):
                now[0] = 131.0
                await send(*args, **kwargs)

            transport.send_mode = delayed
        elif change == "damage":
            await transport.on_message(RejectedFrame(None))
        result = await service.request_mode(
            "location-1",
            AlarmMode.HOME if change == "arm" else AlarmMode.DISARMED,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert result.confirmed is (change == "none")
        assert len(transport.send_calls) == int(change == "none")
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["none", "offline", "discovery", "mode", "phase", "age", "damage", "uncertain"]
)
async def test_entry_delay_bounds_panel_wait_and_rechecks_live_state(monkeypatch, change):
    monkeypatch.setattr("halo_gtk.alarm.service._ENTRY_PREFLIGHT_WAIT", 0.03, raising=False)
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel("all", alarm_state="entry-delay"),), monotonic_clock=lambda: now[0]
    )

    async def pending_read(asset_id, *, epoch, admission=None):
        if admission is None:
            return
        with admission():
            transport.inventory_requests.append((asset_id, epoch))
        if change == "offline":
            transport.connected = False
        elif change == "discovery":
            await service.reconcile(None)
        elif change in {"mode", "phase"}:
            panel = _panel(
                "some" if change == "mode" else "all",
                alarm_state="entry-delay" if change == "mode" else "none",
            )
            await transport.on_message(DeviceInfoDocUpdate(asset_id, (panel,)))
        elif change == "age":
            now[0] += 31
        elif change == "damage":
            await transport.on_message(RejectedFrame(asset_id))
        elif change == "uncertain":
            service._remember_uncertain("location-1")

    transport.request_inventory = pending_read
    try:
        prepared = await asyncio.wait_for(service.prepare_mode("location-1"), timeout=0.5)
        assert bool(prepared.approval_id) is (change == "none")
        assert len(transport.inventory_requests) == 1
        assert not transport.send_calls
        if change == "none":
            # A late authoritative list still completes the shared read.
            await transport.on_message(DeviceInfoDocList("asset-1", transport.documents))
            await _wait_until(lambda: not service._inventory_waiters)
            assert service.snapshot.locations[0].assets[0].inventory_revision == 2
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["none", "mode", "phase", "alarm", "expired", "discovery", "after-list"]
)
async def test_disarm_joins_panel_repair_and_rechecks_the_original_review(change):
    now = [100.0]
    panel = _panel("all", alarm_state="entry-delay")
    service, transport, stop, task = await _start_service((panel,), monotonic_clock=lambda: now[0])
    try:
        prepared = await service.prepare_mode("location-1")
        await transport.on_message(RejectedFrame(None))
        assert not service.snapshot.locations[0].can_set_mode
        confirmation = asyncio.create_task(
            service.request_mode(
                "location-1",
                AlarmMode.DISARMED,
                expected_revision=prepared.location.revision,
                approval_id=prepared.approval_id,
            )
        )
        await asyncio.sleep(0)
        # Neither a second rejection nor a live update can substitute for the list.
        await transport.on_message(RejectedFrame("asset-1"))
        await transport.on_message(DeviceInfoDocUpdate("asset-1", (panel,)))
        await asyncio.sleep(0)
        assert not confirmation.done()
        assert not transport.send_calls
        assert len(transport.inventory_requests) == 2  # Preflight and one repair.
        if change == "mode":
            panel = _panel("some", alarm_state="entry-delay")
        elif change == "phase":
            panel = _panel("all", alarm_state="none")
        elif change == "alarm":
            panel = _panel("all", alarm_state="burglar-alarm")
        elif change == "expired":
            now[0] += 61
        elif change == "discovery":
            await service.reconcile(None)
        await transport.on_message(DeviceInfoDocList("asset-1", (panel,)))
        if change == "after-list":
            # Damage queued behind the reply makes it unusable before the
            # waiting task resumes. Require another fresh read in that case.
            await transport.on_message(RejectedFrame("asset-1"))
        result = await asyncio.wait_for(confirmation, timeout=1)
        expected = change in {"none", "after-list"}
        assert result.confirmed is expected
        assert len(transport.send_calls) == int(expected)
        assert len(transport.inventory_requests) == (3 if change == "after-list" else 2)
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [AlarmMode.DISARMED, AlarmMode.HOME])
async def test_repaired_inventory_preserves_only_disarm_approval(target):
    service, transport, stop, task = await _start_service((_panel("all"),))
    try:
        prepared = await service.prepare_mode("location-1")
        await transport.on_message(RejectedFrame("asset-1"))
        await transport.on_message(DeviceInfoDocList("asset-1", transport.documents))
        result = await service.request_mode(
            "location-1",
            target,
            expected_revision=prepared.location.revision,
            approval_id=prepared.approval_id,
        )
        assert result.confirmed is (target is AlarmMode.DISARMED)
        assert len(transport.send_calls) == int(target is AlarmMode.DISARMED)
        assert len(transport.inventory_requests) == 2
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_disarm_can_request_a_list_when_automatic_repair_is_deferred():
    service, transport, stop, task = await _start_service(
        (_panel("all"),), monotonic_clock=lambda: 100.0
    )
    try:
        await transport.on_message(RejectedFrame("asset-1"))
        await transport.on_message(DeviceInfoDocList("asset-1", transport.documents))
        prepared = await service.prepare_mode("location-1")
        await transport.on_message(RejectedFrame("asset-1"))
        assert len(transport.inventory_requests) == 2
        result = await asyncio.wait_for(
            service.request_mode(
                "location-1",
                AlarmMode.DISARMED,
                expected_revision=prepared.location.revision,
                approval_id=prepared.approval_id,
            ),
            timeout=1,
        )
        assert result.confirmed
        assert len(transport.inventory_requests) == 3
        assert len(transport.send_calls) == 1
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
async def test_pending_repair_cannot_extend_disarm_approval():
    now = [100.0]
    service, transport, stop, task = await _start_service(
        (_panel("all"),), monotonic_clock=lambda: now[0]
    )
    try:
        prepared = await service.prepare_mode("location-1")
        await transport.on_message(RejectedFrame("asset-1"))
        now[0] += 59.95
        result = await asyncio.wait_for(
            service.request_mode(
                "location-1",
                AlarmMode.DISARMED,
                expected_revision=prepared.location.revision,
                approval_id=prepared.approval_id,
            ),
            timeout=1,
        )
        assert result.code == "approval-expired"
        await transport.on_message(DeviceInfoDocList("asset-1", transport.documents))
        assert not transport.send_calls
    finally:
        await _stop(stop, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [AlarmMode.HOME, AlarmMode.DISARMED])
async def test_damaged_panel_retires_bypass_consent_instead_of_retargeting_it(target):
    service, transport, stop, task = await _start_service((_panel("all"), _contact(faulted=True)))
    try:
        prepared = await service.prepare_mode("location-1")
        args = dict(expected_revision=prepared.location.revision, approval_id=prepared.approval_id)
        first = await service.request_mode("location-1", AlarmMode.HOME, **args)
        assert first.status is AlarmCommandStatus.NEEDS_BYPASS
        await transport.on_message(RejectedFrame("asset-1"))
        await transport.on_message(DeviceInfoDocList("asset-1", transport.documents))
        result = await service.request_mode(
            "location-1",
            target,
            **args,
            bypass_zids=first.bypass_ids if target is AlarmMode.HOME else (),
        )
        assert not result.confirmed
        assert not transport.send_calls
    finally:
        await _stop(stop, task)
