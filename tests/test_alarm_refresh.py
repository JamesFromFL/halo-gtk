"""Fixture-only health, inventory boundary and refresh lifecycle regressions."""

import asyncio
from contextlib import nullcontext

import pytest

from halo_gtk.alarm.models import (
    AlarmConnectionStatus,
    AlarmWriteAuthorization,
    TriState,
)
from halo_gtk.alarm.protocol import DeviceDocument, DeviceInfoDocList, DeviceInfoDocUpdate
from halo_gtk.alarm.provider import AlarmLocationSeed, AlarmRefreshStatus
from halo_gtk.alarm.service import RingAlarmService
from halo_gtk.alarm.transport import AlarmTicketAsset


def _panel():
    return DeviceDocument("panel", {"zid": "panel", "deviceType": "security-panel", "mode": "none"})


async def _until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0.001)


class _Transport:
    def __init__(self, assets=None, *, partial=False):
        self.assets = assets or (AlarmTicketAsset("base", "base_station_v1", "online", True),)
        self.partial = partial
        self.connected = False
        self.requests = []
        self.behavior = "reply"
        self.before_admission = None
        self.gate = None
        self.requested = asyncio.Event()
        self.mode_sends = 0

    async def connect_once(self, *, epoch, stop_event, on_open, on_message):
        self.connected = True
        self.epoch = epoch
        self.on_message = on_message
        try:
            await on_open(self.assets)
            for asset in self.assets[:1] if self.partial else self.assets:
                await self.emit_list(asset.asset_id)
            await stop_event.wait()
        finally:
            self.connected = False

    async def emit_list(self, asset_id="base"):
        await self.on_message(
            DeviceInfoDocList(asset_id, (_panel(),) if asset_id == "base" else ())
        )

    async def request_inventory(self, asset_id, *, epoch, admission=None):
        self.requested.set()
        if self.before_admission:
            await self.before_admission()
        if self.gate:
            await self.gate.wait()
        with admission() if admission else nullcontext():
            self.requests.append((asset_id, epoch))
        if self.behavior == "reply":
            await self.emit_list(asset_id)
        elif self.behavior == "patch":
            await self.on_message(DeviceInfoDocUpdate(asset_id, (_panel(),)))
        elif self.behavior == "foreign":
            await self.emit_list("not-in-ticket")

    async def close(self):
        self.connected = False


async def _start(transport=None, **kwargs):
    transport = transport or _Transport()
    service = RingAlarmService(
        object(),
        (AlarmLocationSeed("loc", write_authorization=AlarmWriteAuthorization.ALLOWED),),
        lambda _: None,
        transport_factory=lambda *_: transport,
        poll_interval=0.001,
        refresh_timeout=kwargs.pop("refresh_timeout", 0.03),
        **kwargs,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(service.run(stop))
    await _until(lambda: bool(service.snapshot.locations and service.snapshot.locations[0].devices))
    return service, transport, stop, task


@pytest.mark.asyncio
async def test_refresh_completes_for_identical_full_list_delivered_inside_send():
    service, transport, stop, task = await _start()
    try:
        before = service.snapshot.locations[0]
        result = await service.refresh("loc")
        after = service.snapshot.locations[0]
        assert result.status is AlarmRefreshStatus.REFRESHED
        assert len(transport.requests) == 1
        assert after.revision == before.revision
        assert after.assets[0].inventory_revision == before.assets[0].inventory_revision + 1
        assert after.inventory_monotonic >= before.inventory_monotonic
        assert after.assets[0].on_battery is TriState.ACTIVE
        assert after.assets[0].power_observed_monotonic is not None
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["none", "patch", "foreign"])
async def test_cached_complete_patch_or_foreign_asset_cannot_finish_refresh(behavior):
    service, transport, stop, task = await _start()
    transport.behavior = behavior
    try:
        result = await service.refresh("loc")
        assert result.status is AlarmRefreshStatus.TIMED_OUT
        assert service._inventory_waiters == {}
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_full_list_before_queued_send_admission_cannot_finish_refresh():
    service, transport, stop, task = await _start()
    transport.behavior = "none"
    transport.before_admission = transport.emit_list
    try:
        result = await service.refresh("loc")
        assert result.status is AlarmRefreshStatus.TIMED_OUT
        assert len(transport.requests) == 1
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_refresh_coalesces_caller_cancellation_and_manual_cooldown():
    service, transport, stop, task = await _start()
    transport.gate = asyncio.Event()
    try:
        first = asyncio.create_task(service.refresh("loc"))
        await transport.requested.wait()
        second = asyncio.create_task(service.refresh("loc"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        transport.gate.set()
        assert (await second).status is AlarmRefreshStatus.REFRESHED
        assert len(transport.requests) == 1
        assert (await service.refresh("loc")).status is AlarmRefreshStatus.COOLDOWN
        assert (await service.refresh("loc", force=True)).status is AlarmRefreshStatus.REFRESHED
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_close_drains_refresh_and_rejects_late_admission():
    service, transport, stop, task = await _start(refresh_timeout=1)
    transport.gate = asyncio.Event()
    refresh = asyncio.create_task(service.refresh("loc"))
    await transport.requested.wait()
    await service.close()
    with pytest.raises(asyncio.CancelledError):
        await refresh
    transport.gate.set()
    stop.set()
    await task
    assert not transport.requests
    assert not service._inventory_waiters
    assert not service._refresh_tasks


@pytest.mark.asyncio
async def test_initial_partial_inventory_recovers_with_bounded_reread():
    transport = _Transport(
        (
            AlarmTicketAsset("base", "base_station_v1", "online"),
            AlarmTicketAsset("bridge", "beams_bridge_v1", "online"),
        ),
        partial=True,
    )
    service, transport, stop, task = await _start(
        transport,
        initial_sync_timeout=0.005,
        health_refresh_interval=100,
    )
    try:
        await _until(lambda: service.snapshot.locations[0].inventory.value == "complete")
        assert 1 <= len(transport.requests) <= 2
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_periodic_health_refresh_is_read_only_and_stops_with_service():
    service, transport, stop, task = await _start(health_refresh_interval=0.01)
    await _until(lambda: len(transport.requests) >= 1)
    stop.set()
    await task
    count = len(transport.requests)
    await asyncio.sleep(0.02)
    assert len(transport.requests) == count
    assert transport.mode_sends == 0


@pytest.mark.asyncio
async def test_refresh_result_is_incomplete_when_only_one_asset_answers():
    transport = _Transport(
        (
            AlarmTicketAsset("base", "base_station_v1", "online"),
            AlarmTicketAsset("bridge", "beams_bridge_v1", "offline"),
        )
    )
    service, transport, stop, task = await _start(transport)
    try:
        result = await service.refresh("loc")
        assert result.status is AlarmRefreshStatus.INCOMPLETE
        assert (
            service.snapshot.locations[0].find_asset("bridge").connection
            is AlarmConnectionStatus.OFFLINE
        )
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_expired_panel_after_suspend_is_read_only_until_fresh_inventory():
    now = [100.0]
    service, transport, stop, task = await _start(monotonic_clock=lambda: now[0])
    try:
        before = service.snapshot.locations[0]
        assert before.can_set_mode
        transport.behavior = "none"
        now[0] += 3600
        assert (await service.refresh("loc", force=True)).status is AlarmRefreshStatus.TIMED_OUT
        loc = service.snapshot.locations[0]
        assert loc.security_panel.stale
        assert not loc.can_set_mode
        assert loc.assets[0].inventory_received_at == before.assets[0].inventory_received_at
        assert service.snapshot.status.value == "degraded"
        transport.behavior = "reply"
        await service.refresh("loc", force=True)
        loc = service.snapshot.locations[0]
        assert not loc.security_panel.stale
        assert loc.can_set_mode
        assert service.snapshot.status.value == "online"
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_refresh", [False, True])
async def test_panel_preflight_never_waits_for_an_optional_bridge(parallel_refresh):
    now = [100.0]
    transport = _Transport(
        (
            AlarmTicketAsset("base", "base_station_v1", "online"),
            AlarmTicketAsset("bridge", "beams_bridge_v1", "offline"),
        )
    )
    service, transport, stop, task = await _start(
        transport, monotonic_clock=lambda: now[0], refresh_timeout=0.25
    )
    try:
        now[0] += 31
        if parallel_refresh:
            transport.behavior = "none"
            manual = asyncio.create_task(service.refresh("loc"))
            await _until(lambda: len(transport.requests) == 2)
            transport.behavior = "reply"
        prepared = await asyncio.wait_for(service.prepare_mode("loc"), timeout=0.1)
        assert prepared.approval_id
        assert [asset for asset, _ in transport.requests] == (
            ["base", "bridge", "base"] if parallel_refresh else ["base"]
        )
        if parallel_refresh:
            assert (await manual).status is AlarmRefreshStatus.INCOMPLETE
        assert not service._inventory_waiters
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_a_failed_panel_preflight_cannot_use_recent_cached_data():
    service, transport, stop, task = await _start()
    transport.behavior = "none"
    try:
        prepared = await service.prepare_mode("loc")
        assert not prepared.approval_id
        assert prepared.code == "refresh-timeout"
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_location_removal_during_inventory_returns_unavailable():
    service, transport, stop, task = await _start(refresh_timeout=1)
    transport.gate = asyncio.Event()
    try:
        pending = asyncio.create_task(service.refresh("loc"))
        await transport.requested.wait()
        await service.reconcile(())
        assert (await pending).status is AlarmRefreshStatus.UNAVAILABLE
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_resume_refreshes_short_suspend_before_regular_poll():
    now = [100.0]
    service, transport, stop, task = await _start(monotonic_clock=lambda: now[0])
    try:
        now[0] += 10
        await asyncio.sleep(1.1)
        assert transport.requests
        assert service.snapshot.locations[0].inventory_monotonic == now[0]
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage,expected",
    [
        ("duplicate-panel", {"base"}),
        ("duplicate-key", {"base", "bridge"}),
        ("overflow", {"base"}),
        ("unknown-source", {"base", "bridge"}),
    ],
)
async def test_rejected_frame_retires_inventory_and_rereads_only_trusted_hubs(damage, expected):
    import json
    from types import SimpleNamespace

    import aiohttp

    from halo_gtk.alarm.models import AlarmServiceStatus, AlarmSignal
    from halo_gtk.alarm.transport import RingAlarmTransport
    from tests.test_ring_alarm_transport import _Gateway, _Session, _ticket, _WebSocket

    incoming = asyncio.Queue()
    socket = _WebSocket()
    socket.receive = incoming.get
    assets = [
        {"uuid": "base", "kind": "base_station_v1", "status": "online"},
        {"uuid": "bridge", "kind": "beams_bridge_v1", "status": "online"},
    ]
    gateway = _Gateway(_ticket(assets=assets))
    transport = RingAlarmTransport(
        gateway, AlarmLocationSeed("loc"), session_factory=lambda: _Session(socket)
    )
    snapshots = []
    service = RingAlarmService(
        gateway,
        (AlarmLocationSeed("loc", write_authorization=AlarmWriteAuthorization.ALLOWED),),
        snapshots.append,
        transport_factory=lambda *_: transport,
        poll_interval=0.001,
        monotonic_clock=lambda: 100.0,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(service.run(stop))

    def push(data):
        incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data))

    def inventory(asset):
        body = [{"general": {"v2": dict(_panel().data)}}] if asset == "base" else []
        push(json.dumps({"msg": {"msg": "DeviceInfoDocGetList", "src": asset, "body": body}}))

    try:
        inventory("base")
        inventory("bridge")
        await _until(lambda: service.snapshot.status is AlarmServiceStatus.ONLINE)
        panel = {"device": {"v1": {"zid": "panel", "alarmInfo": {"state": "burglar-alarm"}}}}
        message = {
            "datatype": "DeviceInfoDocType",
            "src": "other" if damage == "unknown-source" else "base",
            "body": [panel, panel] if damage in {"duplicate-panel", "unknown-source"} else [panel],
        }
        frame = json.dumps({"channel": "DataUpdate", "msg": message})
        if damage == "duplicate-key":
            frame = frame.replace('"device":', '"a":1,"a":2,"device":')
        if damage == "overflow":
            frame = frame.replace('"device":', '"a":1e999,"device":')
        push(frame)
        await _until(lambda: len(socket.sent) >= 2 + len(expected))
        location = service.snapshot.locations[0]
        assert service.snapshot.status is AlarmServiceStatus.DEGRADED
        assert {a.asset_id for a in location.assets if a.stale} == expected
        assert location.security_panel.stale and not location.can_set_mode
        assert location.find_asset("base").connection is AlarmConnectionStatus.ONLINE
        assert not any(
            s.locations and s.locations[0].signal is AlarmSignal.BURGLAR for s in snapshots
        )
        rereads = [json.loads(request)["msg"] for request in socket.sent[2:]]
        assert {m["dst"] for m in rereads} == expected
        assert all(m["msg"] == "DeviceInfoDocGetList" for m in rereads)
        for asset in expected:
            inventory(asset)
        await _until(lambda: service.snapshot.locations[0].can_set_mode)
        assert not service.snapshot.locations[0].security_panel.stale
        # Good lists reset the invalid-frame counter, not the repair rate limit.
        for _ in range(10):
            push(frame)
            for asset in expected:
                inventory(asset)
        await _until(
            lambda: all(
                service.snapshot.locations[0].find_asset(asset).inventory_revision == 12
                for asset in expected
            )
        )
        assert len(socket.sent) == 2 + len(expected)
        assert service.snapshot.locations[0].can_set_mode
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_incomplete_reports_cannot_force_a_read_storm_after_each_good_list(monkeypatch):
    monkeypatch.setattr("halo_gtk.alarm.service._REPAIR_INTERVAL", 0.25)
    now = [5.0]
    service, transport, stop, task = await _start(monotonic_clock=lambda: now[0])
    try:
        damaged = DeviceInfoDocUpdate("base", (_panel(),), incomplete=True)
        for _ in range(25):
            await transport.on_message(damaged)
            await transport.emit_list()
        assert transport.requests == [("base", 1)]
        await transport.on_message(damaged)
        assert not service.snapshot.locations[0].can_set_mode
        now[0] += 0.3
        async with asyncio.timeout(2):
            while not service.snapshot.locations[0].can_set_mode:
                await asyncio.sleep(0.01)
        assert transport.requests == [("base", 1)] * 2
    finally:
        stop.set()
        await task
