"""RingClient-owned Intercom lifecycle and GTK snapshot delivery.

Network work stays on the client's asyncio loop. Cached immutable snapshots and
cancelable intents are the only objects shared with the GTK thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections import deque

from halo_gtk.intercom import IntercomAccountSnapshot, IntercomIntent

_log = logging.getLogger(__name__)
_EVENT_LIMIT = 128


class IntercomClientState:
    def __init__(self, client, *, is_current):
        self._client = client
        self._is_current = is_current
        self._lock = threading.Lock()
        self._generation = None
        self._snapshot = IntercomAccountSnapshot(generation=0)
        self._retired = threading.Event()
        self._dispatch_pending = False
        self._callbacks = []
        self._service = None
        self._gateway = None
        self._close_task = None
        self._pending_events = {}
        self._event_task = None
        self._notifications = deque()

    def initialize(self, generation):
        with self._lock:
            self._generation = generation
            self._snapshot = IntercomAccountSnapshot(generation=generation)
            self._dispatch_pending = False
            self._notifications.clear()
            self._retired.clear()

    def invalidate(self, generation):
        # The local fence is shared with producer admission. Never take the
        # global session lock while holding this lock (publication does inverse).
        retired_generation = self._generation
        self._retired.set()
        from gi.repository import GLib

        from halo_gtk.intercom_notifications import withdraw_intercom_notifications

        GLib.idle_add(lambda: (withdraw_intercom_notifications(retired_generation), False)[1])
        with self._lock:
            self._generation = generation
            self._snapshot = IntercomAccountSnapshot(generation=generation)
            self._dispatch_pending = False
            self._notifications.clear()
        self._callbacks.clear()

    def current(self, generation):
        client = self._client
        return (
            not self._retired.is_set()
            and not client._stopped
            and not client._stop_event.is_set()
            and client._authenticated
            and client._ring is not None
            and self._is_current(client, generation)
        )

    def snapshot(self):
        with self._lock:
            return self._snapshot

    def add_callback(self, callback):
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def remove_callback(self, callback):
        with contextlib.suppress(ValueError):
            self._callbacks.remove(callback)

    def _on_snapshot(self, snapshot):
        if not self.current(snapshot.generation):
            return
        with self._lock:
            if self._retired.is_set() or self._generation != snapshot.generation:
                return
            self._snapshot = snapshot
            schedule = not self._dispatch_pending
            self._dispatch_pending = True
        if schedule:
            from gi.repository import GLib

            GLib.idle_add(self._dispatch, snapshot.generation)

    def _dispatch(self, generation):
        if not self.current(generation):
            return False
        with self._lock:
            if self._generation != generation or self._retired.is_set():
                return False
            self._dispatch_pending = False
        for callback in list(self._callbacks):
            if not self.current(generation):
                return False
            snapshot = self.snapshot()
            if snapshot.generation != generation:
                return False
            try:
                callback(snapshot)
            except Exception as exc:
                _log.debug("Intercom snapshot callback failed (%s)", type(exc).__name__)
        return False

    def _get_service(self):
        generation = self._client._published_generation
        if not self.current(generation):
            raise RuntimeError("Ring session was superseded")
        if self._service is None:
            from halo_gtk.intercom import IntercomService
            from halo_gtk.intercom_rest import IntercomRestError, RingIntercomRestGateway

            def admit():
                if not self.current(generation):
                    raise IntercomRestError("session-changed")

            self._gateway = RingIntercomRestGateway(
                self._client._ring.auth,
                transport=self._client._get_ring_json_transport(),
                admission=admit,
            )
            self._service = IntercomService(
                self._gateway,
                self._on_snapshot,
                generation=generation,
                is_current=lambda: self.current(generation),
            )
        return self._service

    async def refresh(self, *, force=False):
        generation = self._client._published_generation
        result = await self._get_service().refresh(force=force)
        if not self.current(generation):
            raise RuntimeError("Ring session was superseded")
        return result

    async def command(self, api_id, *, expected_revision, intent):
        result = await self._get_service().request_unlock(
            api_id, expected_revision=expected_revision, intent=intent
        )
        if not self.current(intent.generation):
            raise RuntimeError("Ring session was superseded")
        return result

    def queue_event(self, event):
        generation = self._client._published_generation
        if not self.current(generation):
            return
        service = self._get_service()
        push = service.prepare_event(event)
        if push is None:
            return
        key = (push.doorbot_id, push.kind, push.id)
        if key in self._pending_events:
            return
        device = service.event_device(push.doorbot_id)
        if device and not device.stale:
            self._observe(service, push, generation)
            return
        if len(self._pending_events) >= _EVENT_LIMIT:
            service.note_omissions()
            return
        self._pending_events[key] = (push, device.identity_epoch if device else None)
        if self._event_task is None:
            self._event_task = asyncio.create_task(self._discover_events(service, generation))

    async def _discover_events(self, service, generation):
        # The client's asyncio loop owns the queue, including arrivals during
        # this single discovery read. Drain without yielding to another reader.
        try:
            snapshot = await service.refresh()
            if not self.current(generation):
                return
            omitted = 0
            for event, epoch in self._pending_events.values():
                device = snapshot.find_device(event.doorbot_id)
                if (
                    device is None
                    or device.stale
                    or (epoch is not None and device.identity_epoch != epoch)
                ):
                    omitted += 1
                    continue
                self._observe(service, event, generation)
            service.note_omissions(omitted)
        except Exception as exc:
            _log.debug("Intercom discovery failed (%s)", type(exc).__name__)
            service.note_omissions(len(self._pending_events))
        finally:
            self._pending_events.clear()
            self._event_task = None

    def _observe(self, service, event, generation):
        device = service.observe_event(event)
        if device is None:
            return
        with self._lock:
            if self._retired.is_set() or self._generation != generation:
                return
            full = len(self._notifications) >= _EVENT_LIMIT
            schedule = not self._notifications
            if not full:
                self._notifications.append(device)
        if full:
            service.note_omissions()
        elif schedule:
            from gi.repository import GLib

            GLib.idle_add(self._dispatch_notifications, generation)

    def _dispatch_notifications(self, generation):
        with self._lock:
            if self._retired.is_set() or self._generation != generation:
                return False
            batch = [self._notifications.popleft() for _ in range(min(8, len(self._notifications)))]
            more = bool(self._notifications)
        for device in batch:
            if not self.current(generation):
                return False
            try:
                self._client._dispatch_intercom_event(device, generation)
            except Exception as exc:
                _log.debug("Intercom notification failed (%s)", type(exc).__name__)
        return more

    async def acknowledge(self, api_id, operation_id):
        return await self._get_service().acknowledge(api_id, operation_id)

    @staticmethod
    def cancel_intent(intent):
        if isinstance(intent, IntercomIntent):
            intent.cancel()

    async def close(self):
        self._retired.set()
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_resources())
        await asyncio.shield(self._close_task)

    async def _close_resources(self):
        task = self._event_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._event_task = None
        self._pending_events.clear()
        with self._lock:
            self._notifications.clear()
        service, gateway = self._service, self._gateway
        try:
            if service is not None:
                # The service owns its feature gateway; neither owns the core.
                await service.close()
            elif gateway is not None:
                await gateway.close()
        finally:
            self._service = self._gateway = None
