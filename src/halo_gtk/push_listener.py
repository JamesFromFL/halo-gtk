"""Supervise one Ring push receiver and its renewal, retry and shutdown timers."""

import asyncio
import logging
from functools import partial

from halo_gtk.push_diagnostics import startup_failure

_log = logging.getLogger(__name__)

STOP_TIMEOUT = 4
_LISTENER_MONITOR_INTERVAL = 2
_LISTENER_START_TIMEOUT = 35
_LISTENER_CONNECT_TIMEOUT = 30
_LISTENER_RECONNECT_MIN = 5
_LISTENER_RECONNECT_MAX = 120
_POLL_GRACE = 5
_POLL_INTERVAL = 15
_POLL_TIMEOUT = 10
LISTENER_CONNECTING = "connecting"
LISTENER_CONNECTED = "connected"
LISTENER_DEGRADED = "degraded"
LISTENER_OFFLINE = "offline"
LISTENER_POLLING = "polling"


class _AlertDelivery:
    """One active-alert reader across all retries of a single client's receiver."""

    def __init__(self, client, tasks):
        self.client = client
        self.tasks = tasks
        self.reader = None
        self.poll_state = None

    def stop_polling(self):
        if self.reader is not None:
            self.reader.cancel()
            self.reader = None
        self.poll_state = None

    def report(self, state):
        if state == LISTENER_CONNECTED or self.client._stop_event.is_set():
            self.stop_polling()
        elif self.reader is None and self.client.is_authenticated:
            # Wait for the first read before declaring both routes offline.
            self.poll_state = LISTENER_CONNECTING
            self.reader = self.tasks.create_task(self._poll())
        # A push retry by itself says nothing about the last active-alert read.
        self.client._set_owned_listener_state(self.poll_state or state)

    async def _poll(self):
        await asyncio.sleep(_POLL_GRACE)
        delay = _POLL_INTERVAL
        while not self.client._stop_event.is_set():
            try:
                async with asyncio.timeout(_POLL_TIMEOUT):
                    alerts = await self.client._poll_camera_alerts()
                if alerts is None or self.reader is not asyncio.current_task():
                    return
                for event in alerts:
                    self.client._on_ring_event(event)
                self.poll_state = LISTENER_POLLING
                delay = _POLL_INTERVAL
            except Exception as exc:
                if self.reader is not asyncio.current_task():
                    return
                _log.debug("Active camera alert check failed (%s)", type(exc).__name__)
                self.poll_state = LISTENER_OFFLINE
                delay = min(delay * 2, _LISTENER_RECONNECT_MAX)
            self.client._set_owned_listener_state(self.poll_state)
            await asyncio.sleep(delay)


async def listen(client, credential_worker, clock) -> None:
    async with asyncio.TaskGroup() as tasks:
        delivery = _AlertDelivery(client, tasks)
        try:
            delivery.report(LISTENER_CONNECTING)
            await _listen(client, credential_worker, clock, delivery.report)
        finally:
            delivery.stop_polling()


async def _listen(client, credential_worker, clock, report) -> None:
    from ring_doorbell import RingEventListener, RingEventListenerConfig

    from halo_gtk.fcm_compat import guard_event_parser, install_fcm_header_compatibility

    install_fcm_header_compatibility()
    # Let the SDK retry briefly within one connection. Halo owns longer
    # outages so backoff never grows inside an invisible SDK retry loop.
    config = RingEventListenerConfig.default_config()

    await asyncio.wrap_future(credential_worker.submit(client._load_owned_event_credentials))
    backoff = _LISTENER_RECONNECT_MIN
    last_rejected = None
    while not client._stop_event.is_set():
        generation, listener_revision, credentials = client._event_listener_context()
        listener = RingEventListener(
            client._ring,
            credentials=credentials,
            credentials_updated_callback=partial(
                client._on_event_credentials_updated,
                generation=generation,
                listener_revision=listener_revision,
            ),
            config=config,
        )
        guard_event_parser(listener)
        listener.add_notification_callback(
            partial(client._on_listener_event, generation, listener_revision)
        )
        connected = False
        try:
            async with asyncio.timeout(_LISTENER_START_TIMEOUT):
                started = await listener.start()
            if started:
                _log.debug("Ring subscribed; waiting for the push receiver")
                connected = await monitor(client, listener, clock, report)
            else:
                _log.warning("Ring push subscription was not confirmed")
        except Exception as exc:
            _log.warning("Ring push listener attempt failed (%s)", startup_failure(exc))
        finally:
            receiver = getattr(listener, "_receiver", None)
            errors = getattr(receiver, "_halo_login_rejections", 0)
            if type(errors) is int and errors > 0 and credentials is not None:
                if errors >= 2 or (not connected and credentials == last_rejected):
                    client._reject_event_credentials(generation, listener_revision, credentials)
                    last_rejected = None
                else:
                    last_rejected = credentials
            else:
                last_rejected = None
            client._retire_event_listener_revision(listener_revision)
            report(LISTENER_OFFLINE)
            await stop_listener(listener)
            _log.info("FCM event listener stopped")

        if not client._stop_event.is_set():
            if connected:
                backoff = _LISTENER_RECONNECT_MIN
            await client._sleep_or_stop(backoff)
            backoff = min(backoff * 2, _LISTENER_RECONNECT_MAX)


async def stop_listener(listener) -> None:
    # The pinned SDK cancels its tasks in stop() without awaiting them.
    # Drain the old receiver before moving on to a replacement.
    receiver = getattr(listener, "_receiver", None)
    tasks = list(getattr(receiver, "tasks", ()))
    refresh = getattr(listener, "session_refresh_task", None)
    if refresh is not None:
        tasks.append(refresh)
    try:
        async with asyncio.timeout(STOP_TIMEOUT):
            await listener.stop()
    except Exception as exc:
        _log.debug("FCM listener shutdown failed (%s)", type(exc).__name__)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            done, _ = await asyncio.wait(tasks, timeout=STOP_TIMEOUT)
            for task in done:
                if not task.cancelled():
                    task.exception()


async def monitor(client, listener, clock, report) -> bool:
    # The pinned SDK starts a one-shot renewal. Take ownership before it
    # issues a competing check-in; keep the existing receiver and callbacks.
    sdk_refresh = listener.session_refresh_task
    if sdk_refresh is not None:
        sdk_refresh.cancel()
        await asyncio.gather(sdk_refresh, return_exceptions=True)
        listener.session_refresh_task = None

    now = clock()
    renew_at = now + listener.SESSION_REFRESH_INTERVAL
    retry = _LISTENER_RECONNECT_MIN
    connect_deadline = now + _LISTENER_CONNECT_TIMEOUT
    connected_once = False
    previous_phase = None
    while not client._stop_event.is_set():
        now = clock()
        receiver = getattr(listener, "_receiver", None)
        phase = getattr(getattr(receiver, "run_state", None), "name", None)
        if phase != previous_phase:
            _log.debug("FCM receiver phase: %s", phase)
            previous_phase = phase
        state = listener_state(listener)
        failures = getattr(receiver, "_halo_login_rejections", 0)
        if type(failures) is int and failures >= 2:
            break
        if state == LISTENER_OFFLINE:
            _log.debug("FCM receiver stopped before listener shutdown")
            break
        if phase == "STARTED":
            if state == LISTENER_CONNECTED and not connected_once:
                _log.info("FCM event listener connected")
                connected_once = True
            connect_deadline = now + _LISTENER_CONNECT_TIMEOUT
        elif now >= connect_deadline:
            _log.warning("FCM receiver did not connect before its deadline (%s)", phase)
            break
        report(state)
        if now >= renew_at or (
            listener.subscribed is not True and retry == _LISTENER_RECONNECT_MIN
        ):
            report(LISTENER_DEGRADED)
            listener.subscribed = False
            try:
                async with asyncio.timeout(30):
                    await client._ring.async_create_session()
                    await listener.add_subscription_to_ring(listener.fcm_token)
            except Exception as exc:
                _log.warning("Ring push subscription renewal failed (%s)", type(exc).__name__)
                listener.subscribed = False
            if listener.subscribed is True:
                renew_at = clock() + listener.SESSION_REFRESH_INTERVAL
                retry = _LISTENER_RECONNECT_MIN
            else:
                renew_at = clock() + retry
                retry = min(retry * 2, _LISTENER_RECONNECT_MAX)
            report(listener_state(listener))
        await client._sleep_or_stop(_LISTENER_MONITOR_INTERVAL)
    return connected_once


def listener_state(listener) -> str:
    receiver = getattr(listener, "_receiver", None)
    run_state = getattr(receiver, "run_state", None)
    name = getattr(run_state, "name", None)
    if name in {"STOPPING", "STOPPED"} or any(
        task.done() for task in getattr(receiver, "tasks", ())
    ):
        return LISTENER_OFFLINE
    if name is None or getattr(listener, "subscribed", None) is not True:
        return LISTENER_DEGRADED
    return LISTENER_CONNECTED if name == "STARTED" else LISTENER_CONNECTING
