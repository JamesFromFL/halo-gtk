"""Camera alert handoff and recovery without a Ring account or real time delays."""

import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import ring_doorbell
from gi.repository import GLib

from halo_gtk import push_listener as push
from halo_gtk import ring_client as rc
from halo_gtk.ring_events import active_camera_alerts


def ding(**changes):
    return {
        "kind": "ding",
        "id": 32,
        "doorbot_id": 7,
        "doorbot_description": "Porch",
        "now": int(time.time()) - 1,
        "expires_in": 30,
        **changes,
    }


@pytest.fixture
def client(monkeypatch):
    client = rc.RingClient()
    client._published_generation = 3
    client._authenticated = True
    devices = [
        SimpleNamespace(id=7, family="doorbots"),
        SimpleNamespace(id=8, family="intercoms"),
    ]
    client._ring = SimpleNamespace(
        devices=lambda: SimpleNamespace(all_devices=devices),
        async_update_dings=AsyncMock(),
        async_update_groups=AsyncMock(),
        dings_data=[ding(), ding(doorbot_id=8)],
    )
    monkeypatch.setattr(rc, "_client", client)
    monkeypatch.setattr(rc, "_active_client_generation", 3)
    monkeypatch.setattr(client, "_load_owned_event_credentials", lambda: None)
    monkeypatch.setattr(push, "_POLL_GRACE", 0)
    return client


def test_active_alerts_only_admit_live_identifiable_camera_events():
    event = ding(now=100)
    rows = [
        None,
        event,
        {**event, "kind": "motion", "id": "33", "doorbot_id": "7"},
        {**event, "kind": "intercom_unlock"},
        {**event, "device_kind": "intercom_video"},
        {**event, "doorbot_id": 10},
        {**event, "id": None},
        {**event, "id": -1},
        {**event, "now": 120},
        {**event, "now": 80},
        {**event, "expires_in": "30"},
        {**event, "expires_in": float("inf")},
        {**event, "expires_in": 10**500},
    ]
    alerts = active_camera_alerts(rows, [7], 110)
    assert [(a.id, a.kind, a.device_name) for a in alerts] == [
        (32, "ding", "Porch"),
        ("33", "motion", "Porch"),
    ]
    assert active_camera_alerts([], [7], 110) == []
    with pytest.raises(ValueError):
        active_camera_alerts({"error": True}, [7], 110)


@pytest.mark.asyncio
async def test_slow_registration_retries_keep_one_reader_and_deliver_once(client, monkeypatch):
    states, queued, listeners = [], [], []
    ready = asyncio.Event()

    def status(state):
        states.append(state)
        if state == push.LISTENER_POLLING:
            ready.set()

    class Listener:
        SESSION_REFRESH_INTERVAL = 3600
        session_refresh_task = None
        subscribed = True

        def __init__(self, *_args, **_kwargs):
            listeners.append(self)
            self._receiver = SimpleNamespace(run_state=SimpleNamespace(name="STARTED"))

        def add_notification_callback(self, callback):
            self.callback = callback

        async def start(self):
            if len(listeners) == 1:
                await ready.wait()
                raise RuntimeError("Unable to register and check in to gcm")
            self.callback(ding(id="32"))
            return True

        async def stop(self):
            pass

    async def advance(delay):
        if delay == push._LISTENER_MONITOR_INTERVAL:
            client._stop_event.set()

    monkeypatch.setattr(ring_doorbell, "RingEventListener", Listener)
    monkeypatch.setattr(client, "_set_owned_listener_state", status)
    monkeypatch.setattr(client, "_sleep_or_stop", advance)
    monkeypatch.setattr(GLib, "idle_add", lambda cb, event, target: queued.append(event))
    await asyncio.wait_for(client._async_listen(), 2)
    assert len(listeners) == 2
    assert states == ["connecting", "polling", "polling", "connected", "offline"]
    assert [event.id for event in queued] == [32]
    client._ring.async_update_dings.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_checks_back_off_and_recover_without_a_false_push_receipt(client, monkeypatch):
    monkeypatch.setattr(rc, "_listener_state", push.LISTENER_CONNECTING)
    monkeypatch.setattr(rc, "_connection_callbacks", [])
    save = Mock()
    monkeypatch.setattr(rc._credential_worker, "submit", save)
    client._ring.dings_data = []
    client._ring.async_update_dings.side_effect = [TimeoutError, OSError, None]
    intervals = []
    done = asyncio.Event()

    async def advance(seconds):
        intervals.append((seconds, rc.listener_state()))
        if len(intervals) == 4:
            done.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "sleep", advance)
    async with asyncio.TaskGroup() as tasks:
        delivery = push._AlertDelivery(client, tasks)
        delivery.report(push.LISTENER_CONNECTING)
        delivery.report(push.LISTENER_OFFLINE)
        assert rc.listener_state() == push.LISTENER_CONNECTING
        await asyncio.wait_for(done.wait(), 1)
        delivery.stop_polling()
    assert intervals == [(0, "connecting"), (30, "offline"), (60, "offline"), (15, "polling")]
    assert client.recent_activity.snapshot() == ((), False, False)
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["connected", "logout", "stop"])
async def test_inflight_check_cannot_publish_after_recovery_or_retirement(
    client, monkeypatch, cause
):
    entered, finish = asyncio.Event(), asyncio.Event()
    states, delivered = [], []

    async def slow_request():
        entered.set()
        # Simulate a library returning a response during cancellation.
        with contextlib.suppress(asyncio.CancelledError):
            await finish.wait()

    client._ring.async_update_dings.side_effect = slow_request
    monkeypatch.setattr(client, "_set_owned_listener_state", states.append)
    monkeypatch.setattr(client, "_on_ring_event", delivered.append)
    async with asyncio.TaskGroup() as tasks:
        delivery = push._AlertDelivery(client, tasks)
        delivery.report(push.LISTENER_CONNECTING)
        await asyncio.wait_for(entered.wait(), 1)
        if cause == "connected":
            delivery.report(push.LISTENER_CONNECTED)
        elif cause == "logout":
            monkeypatch.setattr(rc, "_active_client_generation", 4)
        else:
            client._stop_event.set()
        finish.set()
    assert not delivered
    assert states == (["connecting", "connected"] if cause == "connected" else ["connecting"])


@pytest.mark.asyncio
async def test_normal_connection_and_inventory_do_not_poll(client, monkeypatch):
    states = []
    monkeypatch.setattr(client, "_set_owned_listener_state", states.append)
    async with asyncio.TaskGroup() as tasks:
        delivery = push._AlertDelivery(client, tasks)
        delivery.report(push.LISTENER_CONNECTING)
        delivery.report(push.LISTENER_CONNECTED)
        await client._refresh_ancillary_data(client._ring)
    assert states == ["connecting", "connected"]
    client._ring.async_update_groups.assert_awaited_once()
    client._ring.async_update_dings.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [True, False])
async def test_only_repeated_receiver_rejection_replaces_owned_push_registration(
    client, monkeypatch, reject
):
    saved = {"registration": {"token": "fixture"}}
    client._event_credentials = saved
    cleared = Mock()
    monkeypatch.setattr(rc, "clear_ring_event_credentials", cleared)
    monkeypatch.setattr(client, "_sleep_or_stop", AsyncMock())
    seen = []

    class Listener:
        def __init__(self, _ring, *, credentials, **_kwargs):
            seen.append(credentials)
            self._receiver = SimpleNamespace(_halo_login_rejections=int(reject))

        def add_notification_callback(self, *_):
            pass

        async def start(self):
            if len(seen) == 3:
                client._stop_event.set()
            return False

        async def stop(self):
            pass

    monkeypatch.setattr(ring_doorbell, "RingEventListener", Listener)
    await push._listen(client, rc._credential_worker, time.monotonic, lambda _state: None)
    await asyncio.wrap_future(rc._credential_worker.submit(lambda: None))
    assert seen == [saved, saved, None if reject else saved]
    assert cleared.call_count == int(reject)


def test_push_registration_clear_cannot_remove_newer_credentials(client, monkeypatch):
    cleared = Mock()
    monkeypatch.setattr(rc, "clear_ring_event_credentials", cleared)
    client._event_credentials = {"registration": {"token": "original"}}
    generation, revision, previous = client._event_listener_context()
    client._event_credentials = {"registration": {"token": "replacement"}}
    client._reject_event_credentials(generation, revision, previous)
    cleared.assert_not_called()
    assert client._event_credentials["registration"]["token"] == "replacement"


@pytest.mark.asyncio
async def test_receiver_skips_unknown_categories_and_keeps_listening():
    from halo_gtk import fcm_compat

    auth = SimpleNamespace(get_device_model=lambda: "synthetic")
    listener = ring_doorbell.RingEventListener(SimpleNamespace(auth=auth))
    fcm_compat.guard_event_parser(listener)
    received = []
    listener.add_notification_callback(received.append)
    base = {
        "android_config": '{"category":"unrecognized"}',
        "data": '{"device":{"id":42},"event":{}}',
    }
    for _ in range(3):
        listener._on_notification({"data": base}, "")
    assert not received
    valid = dict(
        base,
        android_config='{"category":"motion"}',
        data='{"device":{"id":42},"event":{"ding":{"id":"8","created_at":"2025-02-01T00:00:00Z","subtype":"motion"}}}',
    )
    listener._on_notification({"data": valid}, "")
    assert len(received) == 1 and received[0].id == 8


def test_camera_push_without_recording_id_reaches_gtk_without_collapsing_presses(
    client, monkeypatch
):
    from halo_gtk import fcm_compat, notifications

    listener = ring_doorbell.RingEventListener(
        SimpleNamespace(auth=SimpleNamespace(get_device_model=lambda: "fixture"))
    )
    assert fcm_compat.guard_event_parser(listener)
    listener.add_notification_callback(lambda event: client._on_listener_event(3, 0, event))
    alerts = []
    monkeypatch.setattr(GLib, "idle_add", lambda cb, *args: cb(*args))
    monkeypatch.setattr(notifications, "send_ring_notification", lambda e, t: alerts.append(t))
    payload = {
        "data": {
            "android_config": '{"category":"com.ring.pn.live-event.ding"}',
            "data": '{"device":{"id":7},"event":{}}',
        }
    }
    listener._on_notification(payload, "one")
    listener._on_notification(payload, "two")
    client._retire_event_listener_revision()
    listener._on_notification(payload, "retired")
    assert [(t.kind, t.device_id, t.event_id) for t in alerts] == [("ding", 7, None)] * 2
    assert all(t.preview_lease is None for t in alerts)
