"""Intercom publication, bounded event work and client shutdown ordering."""

import asyncio
import json
import time
from dataclasses import replace
from types import MappingProxyType

import pytest

from halo_gtk.intercom import IntercomAccountSnapshot, IntercomIntent
from tests.test_alarm_rest import Response, fake_auth
from tests.test_intercom import inventory
from tests.test_ring_client_light_groups import active as lighting_active


def active(monkeypatch, auth=None):
    client = lighting_active(monkeypatch, auth)
    client._intercoms.initialize(7)
    return client


def test_intercom_cached_snapshot_is_lazy_and_retirement_clears_names(monkeypatch):
    from gi.repository import GLib

    jobs = []
    monkeypatch.setattr(GLib, "idle_add", lambda *args: jobs.append(args))
    client = active(monkeypatch)
    assert client.get_intercom_snapshot() == IntercomAccountSnapshot(7)
    assert client._ring_json_transport is None
    seen = []
    client.add_intercom_callback(seen.append)
    snapshot = IntercomAccountSnapshot(7, revision=1)
    client._intercoms._on_snapshot(snapshot)
    client._intercoms._on_snapshot(replace(snapshot, revision=2))
    assert len(jobs) == 1
    callback, *args = jobs.pop()
    callback(*args)
    assert seen == [replace(snapshot, revision=2)]
    client._intercoms._on_snapshot(replace(snapshot, revision=3))
    client._intercoms.invalidate(8)
    for callback, *args in jobs:
        callback(*args)
    assert len(seen) == 1 and client.get_intercom_snapshot() == IntercomAccountSnapshot(8)


@pytest.mark.asyncio
async def test_actual_client_gateway_queued_unlock_is_fenced_before_send_on_retirement(monkeypatch):
    gate = asyncio.Event()
    auth, calls, _ = fake_auth(Response(json.dumps(inventory()).encode()), Response(gate=gate))
    client = active(monkeypatch, auth)
    await client._intercoms.refresh()
    device = client.get_intercom_snapshot().find_device(42)
    core = client._get_ring_json_transport()
    blocker = asyncio.create_task(
        core.request_write("https://api.ring.com/occupied", method="PUT", json=None)
    )
    while len(calls) < 2:
        await asyncio.sleep(0)
    approval = IntercomIntent(7, 42, device.revision, device.identity_epoch)
    release = asyncio.create_task(
        client._intercoms.command(42, expected_revision=device.revision, intent=approval)
    )
    while not core._commands:
        await asyncio.sleep(0)
    client._intercoms.invalidate(8)
    gate.set()
    await blocker
    with pytest.raises(RuntimeError, match="superseded"):
        await release
    assert [(method, url) for method, url, *_ in calls][1:] == [
        ("PUT", "https://api.ring.com/occupied")
    ]
    await client._intercoms.close()
    assert not core._closed
    await core.close()


def push(device=42, event_id=12):
    return {
        "doorbot_id": device,
        "id": event_id,
        "kind": "ding",
        "device_kind": "intercom_handset_audio",
        "now": time.time(),
    }


@pytest.fixture
def jobs(monkeypatch):
    from gi.repository import GLib

    callbacks = []
    monkeypatch.setattr(GLib, "idle_add", lambda *args: callbacks.append(args))
    return callbacks


@pytest.mark.asyncio
async def test_intercom_event_work_is_bounded_and_joined_on_close(monkeypatch, jobs):
    gate = asyncio.Event()
    auth, calls, _ = fake_auth(Response(json.dumps(inventory()).encode(), gate=gate))
    client = active(monkeypatch, auth)
    for number in range(1, 136):
        client._intercoms.queue_event(push(event_id=number))
    assert len(client._intercoms._pending_events) == 128
    assert client.get_intercom_snapshot().omitted_events == 7
    await asyncio.sleep(0)
    await asyncio.gather(client._intercoms.close(), client._intercoms.close())
    assert client._intercoms._event_task is None
    assert not client._intercoms._pending_events
    assert client._intercoms._service is None
    assert len(calls) <= 1
    await client._get_ring_json_transport().close()


@pytest.mark.asyncio
async def test_burst_across_handsets_shares_lazy_discovery_and_never_writes(monkeypatch, jobs):
    gate = asyncio.Event()
    ids = list(range(42, 52))
    rows = [inventory(id=i, device_id=f"handset{i}")["other"][0] for i in ids]
    auth, calls, _ = fake_auth(Response(json.dumps({"other": rows}).encode(), gate=gate))
    client = active(monkeypatch, auth)
    seen = []
    monkeypatch.setattr(client, "_dispatch_intercom_event", lambda d, g: seen.append((d.api_id, g)))
    for api_id in ids:
        event = push(api_id)
        client._on_ring_event(MappingProxyType(event))
        client._on_ring_event(event)
        client._on_ring_event(dict(event, is_update=True))
        event["doorbot_id"] = 1
        await asyncio.sleep(0)
    assert not seen and len(client._intercoms._pending_events) == 10
    gate.set()
    await client._intercoms._event_task
    snapshot = client.get_intercom_snapshot()
    assert snapshot.omitted_events == 0
    assert all(len(snapshot.find_device(i).observations) == 1 for i in ids)
    assert len(jobs) == 2  # One snapshot and one batched GTK delivery.
    for callback, *args in jobs:
        if callback(*args):
            assert len(seen) == 8
            assert not callback(*args)
    assert seen == [(i, 7) for i in ids]
    assert [method for method, *_ in calls] == ["GET"]
    await client._intercoms.close()
    await client._get_ring_json_transport().close()


@pytest.mark.asyncio
async def test_fresh_event_bypasses_slow_discovery_and_missing_device_is_counted(monkeypatch, jobs):
    gate = asyncio.Event()
    data = json.dumps(inventory()).encode()
    auth, calls, _ = fake_auth(Response(data), Response(data, gate=gate))
    client = active(monkeypatch, auth)
    snapshot = await client._intercoms.refresh()
    monkeypatch.setattr(
        client._intercoms._service, "_elapsed_clock", lambda: snapshot.read_retry_after + 1
    )
    client._on_ring_event(push(device=99))
    while len(calls) < 2:
        await asyncio.sleep(0)
    client._on_ring_event(push())
    client._on_ring_event(push())
    assert len(client.get_intercom_snapshot().find_device(42).observations) == 1
    assert not gate.is_set()
    gate.set()
    await client._intercoms._event_task
    assert client.get_intercom_snapshot().omitted_events == 1
    assert [method for method, *_ in calls] == ["GET", "GET"]
    await client._intercoms.close()
    await client._get_ring_json_transport().close()


@pytest.mark.asyncio
async def test_stale_event_is_not_reassigned_to_replacement_hardware(monkeypatch, jobs):
    auth, calls, _ = fake_auth(
        Response(json.dumps(inventory()).encode()),
        Response(json.dumps(inventory(device_id="replacement")).encode()),
    )
    client = active(monkeypatch, auth)
    old = (await client._intercoms.refresh()).find_device(42)
    monkeypatch.setattr(
        client._intercoms._service, "_elapsed_clock", lambda: old.inventory_monotonic + 31
    )
    client._on_ring_event(push())
    await client._intercoms._event_task
    snapshot = client.get_intercom_snapshot()
    assert len(calls) == 2 and snapshot.omitted_events == 1
    assert snapshot.find_device(42).identity_epoch != old.identity_epoch
    assert not snapshot.find_device(42).observations and not client._intercoms._notifications
    await client._intercoms.close()
    await client._get_ring_json_transport().close()


@pytest.mark.asyncio
async def test_backlogged_desktop_delivery_is_bounded_and_fenced_on_retirement(monkeypatch, jobs):
    auth, calls, _ = fake_auth(Response(json.dumps(inventory()).encode()))
    client = active(monkeypatch, auth)
    await client._intercoms.refresh()
    for number in range(1, 131):
        client._on_ring_event(push(event_id=number))
    assert client._intercoms._event_task is None
    assert len(client._intercoms._notifications) == 128
    assert client.get_intercom_snapshot().omitted_events == 2
    assert len(calls) == 1 and len(jobs) == 2
    client._intercoms.invalidate(8)
    assert not client._intercoms._notifications
    assert client.get_intercom_snapshot().omitted_events == 0
    for callback, *args in jobs:
        assert not callback(*args)
    await client._intercoms.close()
    await client._get_ring_json_transport().close()


@pytest.mark.asyncio
async def test_polled_intercom_push_reaches_known_stale_handset(monkeypatch, jobs):
    from halo_gtk.ring_events import active_intercom_alerts

    auth, calls, _ = fake_auth(Response(json.dumps(inventory()).encode()), Response(status=503))
    client = active(monkeypatch, auth)
    snapshot = await client._intercoms.refresh()
    service = client._intercoms._service
    monkeypatch.setattr(service, "_elapsed_clock", lambda: snapshot.read_retry_after + 120)
    row = dict(push(), expires_in=30)
    alerts = active_intercom_alerts(
        [row, dict(row, expires_in=0), dict(row, now=row["now"] - 60)], row["now"] - 10
    )
    assert len(alerts) == 1
    client._on_ring_event(alerts[0])
    await client._intercoms._event_task
    assert len(client.get_intercom_snapshot().find_device(42).observations) == 1
    assert len(calls) == 2 and client._intercoms._event_task is None
    await client._intercoms.close()
    await client._get_ring_json_transport().close()
