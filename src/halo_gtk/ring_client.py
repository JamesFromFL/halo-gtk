"""Ring API integration layer.

Wraps python-ring-doorbell (0.9.x async API) and provides a synchronous
interface for use from GTK main-thread code.

Architecture
------------
A single asyncio event loop runs in a persistent daemon thread.  All
ring-doorbell coroutines are submitted to that loop via
``asyncio.run_coroutine_threadsafe`` and awaited synchronously from the
calling thread.  The FCM event listener also runs as a long-lived async
task on the same loop.

ring-doorbell manages its own aiohttp ClientSession internally (created
lazily in Auth._session on first use).  We do not inject a custom session —
doing so caused 406 Not Acceptable on /clients_api/session because the
default Accept header we were adding conflicted with Ring's CDN/load balancer
behaviour on that endpoint.

Usage
-----
    from halo_gtk.ring_client import get_client, init_client, init_client_from_cache

    # Fresh login (raises Requires2FAError if 2FA needed)
    client = init_client(email, password)

    # Second attempt after 2FA prompt
    client = init_client(email, password, otp_code="123456")

    # Restore from cache on startup (returns None if no cache)
    client = init_client_from_cache()

    client.start()   # start FCM event listener
    client.stop()    # call on app shutdown
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial, wraps
from typing import Any

from halo_gtk import account_recovery
from halo_gtk.alarm.events import MAX_PENDING_EVENTS, AlarmEventBuffer, AlarmEventReducer
from halo_gtk.alarm.models import (
    AlarmAccountSnapshot,
    AlarmConnectionStatus,
    AlarmMode,
    AlarmServiceStatus,
    alarm_monotonic_time,
    empty_alarm_snapshot,
)
from halo_gtk.alarm.provider import (
    AlarmCommandResult,
    AlarmCommandSupersededError,
    AlarmLocationSeed,
    AlarmModePreparation,
    AlarmRefreshResult,
    AlarmRefreshStatus,
    validated_alarm_seeds,
)
from halo_gtk.alarm.rest import DEVICES_ENDPOINT, LOCATIONS_ENDPOINT
from halo_gtk.alarm.rest import RingAlarmRestGateway as _RingAlarmRestGateway
from halo_gtk.camera_privacy import (
    CAMERA_FAMILIES,
    CameraPrivacy,
    CameraPrivacyReadbackError,
    privacy_time,
    ring_privacy_receipt,
)
from halo_gtk.chime_client import ChimeClientState
from halo_gtk.intercom_client import IntercomClientState
from halo_gtk.light_groups_client import LightGroupsClientState
from halo_gtk.lighting_actions import LightingActions
from halo_gtk.local_alarm_history import LocalAlarmHistory, LocalHistoryError
from halo_gtk.preview import CachedSnapshot, PreviewManager
from halo_gtk.ring_events import (
    RecentCameraActivity,
    camera_event,
    event_field,
    normalized_event_kind,
)
from halo_gtk.secret_store import (
    clear_ring_account_email,
    clear_ring_event_credentials,
    clear_ring_token,
    history_profile_for_account,
    load_ring_account_email,
    load_ring_event_credentials,
    load_ring_token,
    save_ring_account_email,
    save_ring_event_credentials,
    save_ring_token,
    valid_history_profile,
    validate_ring_event_credentials,
)
from halo_gtk.snapshot_http import authenticated_snapshot_url
from halo_gtk.snapshot_http import snapshot_bytes as _bounded_snapshot_bytes

_log = logging.getLogger(__name__)

_client: RingClient | None = None
_session_lock = threading.RLock()
_alarm_command_lock = threading.RLock()
_session_generation = 0
_active_client_generation = 0
_account_email_cache: str | None = None
_account_email_loaded = False
# Queue account credential operations in one order; GTK session readers never
# need to wait for Secret Service. Logout enqueues its clear under _session_lock.
_credential_worker = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="halo-credentials"
)

# ring-doorbell invokes its token updater synchronously. During refresh the
# callback only queues the write. The enclosing coroutine waits for durability.
_REFRESH_WRITES: ContextVar[list[concurrent.futures.Future] | None] = ContextVar(
    "refresh_writes", default=None
)

_APP_USER_AGENT = "android:com.ringapp"
_DEFAULT_CALL_TIMEOUT = 90
_HISTORY_RAW_LIMIT = 50
_HISTORY_CONCURRENCY = 3
_HISTORY_PAGE_TIMEOUT = 24.0
_HISTORY_CAMERA_TIMEOUT = 8.0
_PREVIEW_CALL_TIMEOUT = 15
_LISTENER_STOP_TIMEOUT = 4
_ALARM_STOP_TIMEOUT = 4
_ASYNC_CLOSE_TIMEOUT = 5
_LOOP_JOIN_TIMEOUT = 5
_LOOP_START_TIMEOUT = 5
_DEVICE_REFRESH_TTL = 8
_LISTENER_MONITOR_INTERVAL = 2
_LISTENER_START_TIMEOUT = 35
_LISTENER_CONNECT_TIMEOUT = 30
_LISTENER_RECONNECT_MIN = 5
_LISTENER_RECONNECT_MAX = 120
_RING_LOCATIONS_ENDPOINT = "https://api.ring.com/devices/v1/locations"
_ALARM_LOCATION_DISCOVERY_TIMEOUT = 10
_ALARM_HUB_FAMILIES = frozenset({"base_stations", "beams_bridges"})
_LOCAL_HISTORY_ACCESS_TTL = 300
_LOCAL_HISTORY_WORKERS = threading.BoundedSemaphore(2)
_PREVIEW_CALL_SLOTS = threading.BoundedSemaphore(2)
_CAMERA_PREVIEW_LEASE = ContextVar("camera_preview_lease", default=None)


def _bounded_preview(method):
    """Bound a whole preview (including SDK waits) and track stop cancellation."""

    @wraps(method)
    async def call(self, *args, **kwargs):
        task = asyncio.current_task()
        entered = False
        context_token = None
        try:
            admission = _CAMERA_PREVIEW_LEASE.get()
            if admission is None:
                if method.__name__ == "_async_history_snapshot_bytes":
                    return None
                device = args[0] if args else None
                if method.__name__ == "_async_cached_snapshot_bytes":
                    device = self.get_device_by_id(device)
                lease = self.camera_privacy.acquire(device, "preview")
                if lease is None:
                    return None
                context_token = _CAMERA_PREVIEW_LEASE.set((self, lease))
            async with asyncio.timeout(_PREVIEW_CALL_TIMEOUT):
                with self._preview_tasks_lock:
                    nested = task in self._preview_tasks
                    if nested:
                        self._preview_tasks[task] += 1
                        entered = True
                if not nested:
                    while not _PREVIEW_CALL_SLOTS.acquire(blocking=False):
                        if not self._preview_is_current():
                            return None
                        await asyncio.sleep(0.025)
                    with self._preview_tasks_lock:
                        self._preview_tasks[task] = 1
                    entered = True
                if not self._preview_is_current():
                    return None
                result = await method(self, *args, **kwargs)
                return result if self._preview_is_current() else None
        except TimeoutError:
            return None
        finally:
            if context_token is not None:
                _CAMERA_PREVIEW_LEASE.reset(context_token)
            if entered:
                with self._preview_tasks_lock:
                    self._preview_tasks[task] -= 1
                    if self._preview_tasks[task] == 0:
                        del self._preview_tasks[task]
                        _PREVIEW_CALL_SLOTS.release()

    return call


# Real-time event-listener connection state, surfaced to the UI for an
# "events offline / reconnecting" indicator. Module-level so subscribers survive
# the client being recreated on re-login.
LISTENER_CONNECTING = "connecting"
LISTENER_CONNECTED = "connected"
LISTENER_DEGRADED = "degraded"
LISTENER_OFFLINE = "offline"

_listener_state = LISTENER_OFFLINE
_connection_callbacks: list = []


@dataclass
class CameraHistoryPage:
    devices: list
    events: list[dict[str, Any]] = field(default_factory=list)
    cursors: dict[int, int] = field(default_factory=dict)
    exhausted: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)


class SessionSupersededError(RuntimeError):
    """Raised when a newer login or logout invalidates session work."""


class SignInAttempt:
    """Dismissal is allowed up to admission of the final keyring write."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._committing = False

    def cancel(self) -> bool:
        with self._lock:
            if self._committing:
                return False
            self._cancelled = True
            return True

    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def admit(self) -> bool:
        with self._lock:
            if self._cancelled:
                return False
            self._committing = True
            return True


def _install_serialized_auth_refresh(auth) -> None:
    """Serialize token rotation and deduplicate stale in-flight request refreshes."""
    if getattr(auth, "_halo_refresh_serialized", False):
        return

    original_refresh = getattr(auth, "async_refresh_tokens", None)
    if not callable(original_refresh):
        return
    refresh_lock = asyncio.Lock()
    completed_refreshes = 0
    last_result = None
    request_refresh_generation: ContextVar[int | None] = ContextVar(
        "ring_request_refresh_generation",
        default=None,
    )

    @contextlib.contextmanager
    def request_scope():
        """Capture the token generation before either SDK or bounded image I/O."""
        token = request_refresh_generation.set(completed_refreshes)
        try:
            yield
        finally:
            request_refresh_generation.reset(token)

    async def serialized_refresh():
        nonlocal completed_refreshes, last_result
        observed_refreshes = completed_refreshes
        request_generation = request_refresh_generation.get()
        async with refresh_lock:
            if request_generation is not None and completed_refreshes != request_generation:
                return last_result
            if completed_refreshes != observed_refreshes:
                return last_result
            writes = []
            scope = _REFRESH_WRITES.set(writes)
            try:
                result = await original_refresh()
            finally:
                _REFRESH_WRITES.reset(scope)
            for write in writes:
                # The SDK already rotated the token. Cancelling an HTTP request
                # must not cancel the queued save, including during shutdown.
                pending = asyncio.wrap_future(write)
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    pending.add_done_callback(_report_detached_save)
                    raise
            last_result = result
            completed_refreshes += 1
            return last_result

    auth.async_refresh_tokens = serialized_refresh
    auth._halo_auth_request_scope = request_scope
    original_query = getattr(auth, "async_query", None)
    if callable(original_query):

        async def generation_tracked_query(*args, **kwargs):
            with request_scope():
                return await original_query(*args, **kwargs)

        auth.async_query = generation_tracked_query
    auth._halo_refresh_serialized = True


def _install_device_inventory_refresh(ring) -> None:
    """Reconcile the pinned SDK collection before each group discovery."""
    if getattr(ring, "_halo_inventory_refresh_installed", False):
        return
    update_devices = getattr(ring, "async_update_devices", None)
    if not callable(update_devices) or not hasattr(ring, "_devices"):
        return

    async def refresh_devices():
        from ring_doorbell.const import DEVICES_ENDPOINT as SDK_DEVICES_ENDPOINT

        # Keep the original hub rows. SDK indexing by ID loses malformed
        # collections and can silently collapse two rows with the same ID.
        response = await ring.async_query(SDK_DEVICES_ENDPOINT)
        raw = response.json()
        ring._halo_alarm_hubs = {
            family: raw[family] for family in _ALARM_HUB_FAMILIES if family in raw
        }
        from halo_gtk.inventory import reconcile_inventory

        reconcile_inventory(ring, raw)

    ring.async_update_devices = refresh_devices
    ring._halo_inventory_refresh_installed = True


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def get_client() -> RingClient | None:
    """Return the active RingClient, or None if not yet initialised."""
    with _session_lock:
        return _client


def session_generation() -> int:
    """Fence delayed startup retries against any newer sign-in or sign-out."""
    with _session_lock:
        return _session_generation


def _begin_session_operation() -> int:
    global _session_generation
    with _session_lock:
        _session_generation += 1
        return _session_generation


def _new_session_candidate() -> RingClient:
    client = RingClient()
    defer_persistence = getattr(client, "_defer_auth_token_persistence", None)
    if callable(defer_persistence):
        defer_persistence()
    return client


def _persist_token(client: RingClient, token: dict) -> None:
    profile = getattr(client, "_history_profile", None)
    if valid_history_profile(profile):
        save_ring_token(token, history_profile=profile)
    else:
        _save_token(token)


def _save_token_for_client(client: RingClient, generation: int, token: dict) -> None:
    def persist():
        if not _is_active_client_generation(client, generation):
            raise SessionSupersededError("Ring session was superseded")
        _persist_token(client, token)

    write = _credential_worker.submit(persist)
    writes = _REFRESH_WRITES.get()
    if writes is None:
        write.result()
    else:
        writes.append(write)


def _report_detached_save(future) -> None:
    if not future.cancelled() and (error := future.exception()) is not None:
        _log.warning("A cancelled refresh could not save the token (%s)", type(error).__name__)


def _publish_session_candidate(
    client: RingClient, generation: int, attempt: SignInAttempt | None = None
) -> tuple[bool, RingClient | None]:
    return _credential_worker.submit(
        _persist_and_publish_candidate, client, generation, attempt
    ).result()


def _persist_and_publish_candidate(
    client: RingClient, generation: int, attempt: SignInAttempt | None = None
) -> tuple[bool, RingClient | None]:
    global _active_client_generation, _client
    with _session_lock:
        if generation != _session_generation or (attempt is not None and attempt.cancelled()):
            return False, None
        previous_generation = _active_client_generation

    if account_recovery.cleanup_pending():
        raise RuntimeError("Clear the previous saved sign-in in Settings before signing in.")
    bind_history = getattr(client, "_bind_history_account", None)
    if callable(bind_history):
        bind_history()
    with _session_lock:
        if generation != _session_generation or (attempt is not None and not attempt.admit()):
            return False, None
    activate_persistence = getattr(client, "_activate_auth_token_persistence", None)
    if callable(activate_persistence):
        activate_persistence(lambda token: _save_token_for_client(client, generation, token))

    with _alarm_command_lock, _session_lock:
        # The worker admits candidate commits in order. A newer pending login
        # can follow this commit; an intervening logout or shutdown retires it.
        if _active_client_generation != previous_generation:
            return False, None
        previous = _client
        _active_client_generation = generation
        client._published_generation = generation
        initialize_alarm = getattr(client, "_initialize_alarm_generation", None)
        if callable(initialize_alarm):
            initialize_alarm(generation)
        client_chimes = getattr(client, "_chimes", None)
        if client_chimes is not None:
            client_chimes.initialize(generation)
        for name in ("_light_groups", "_lighting_actions", "_intercoms"):
            feature = getattr(client, name, None)
            if feature is not None:
                feature.initialize(generation)
        _client = client
        if previous is not None and previous is not client:
            invalidate_alarm = getattr(previous, "_invalidate_alarm_state", None)
            if callable(invalidate_alarm):
                invalidate_alarm(generation)
            previous_chimes = getattr(previous, "_chimes", None)
            if previous_chimes is not None:
                previous_chimes.invalidate(generation)
            for name in ("_light_groups", "_lighting_actions", "_intercoms"):
                feature = getattr(previous, name, None)
                if feature is not None:
                    feature.invalidate(generation)
        return True, previous


def _stop_client_quietly(client: RingClient | None) -> None:
    if client is None:
        return
    try:
        client.stop()
    except Exception as exc:
        _log.debug("Failed to stop discarded Ring client: %s", exc)


def _clear_account_credentials() -> None:
    account_recovery.begin_cleanup()
    first_error = None
    for clear_secret in (_clear_token, clear_ring_account_email, clear_ring_event_credentials):
        try:
            clear_secret()
        except Exception as exc:
            first_error = first_error or exc
    if first_error is not None:
        raise first_error
    account_recovery.finish_cleanup()


def retry_credential_cleanup() -> bool:
    """Retry a failed erase without signing out a replacement session."""

    def retry() -> bool:
        if get_client() is not None or not account_recovery.cleanup_pending():
            return False
        _clear_account_credentials()
        return True

    return _credential_worker.submit(retry).result()


def _clear_rejected_cache_if_current(generation: int) -> None:
    global _account_email_cache, _account_email_loaded
    with _session_lock:
        active = _client
        if generation != _session_generation or (active is not None and active.is_authenticated):
            return
        _account_email_cache = None
        _account_email_loaded = True
        cleared = _credential_worker.submit(_clear_account_credentials)
    try:
        cleared.result()
    except Exception as exc:
        _log.warning("Could not remove rejected credentials (%s)", type(exc).__name__)


def get_account_email() -> str | None:
    """Return the signed-in email; an uncached request runs on the credential worker."""
    with _session_lock:
        if _account_email_loaded:
            return _account_email_cache
        generation = _active_client_generation
    return _credential_worker.submit(_load_account_email, generation).result()


def _load_account_email(generation) -> str | None:
    global _account_email_cache, _account_email_loaded
    with _session_lock:
        if _account_email_loaded or generation != _active_client_generation:
            return _account_email_cache
    email = load_ring_account_email()
    with _session_lock:
        if not _account_email_loaded and generation == _active_client_generation:
            _account_email_cache = email
            _account_email_loaded = True
        return _account_email_cache


def get_cached_account_email() -> str | None:
    """Return the in-memory account email without touching Secret Service."""
    return _account_email_cache


def warm_account_email_cache() -> str | None:
    """Populate the in-memory account email cache from Secret Service."""
    return get_account_email()


def listener_state() -> str:
    """Return the current real-time event-listener connection state."""
    return _listener_state


def add_connection_state_callback(callback) -> None:
    """Register a callback invoked (GTK main thread) with the new listener state."""
    if callback not in _connection_callbacks:
        _connection_callbacks.append(callback)


def remove_connection_state_callback(callback) -> None:
    with contextlib.suppress(ValueError):
        _connection_callbacks.remove(callback)


def _is_active_client_generation(client: RingClient, generation: int | None) -> bool:
    """Return whether *client* still owns *generation* of the global session."""
    if generation is None:
        return False
    with _session_lock:
        return (
            _client is client
            and _active_client_generation == generation
            and client._published_generation == generation
        )


def _set_listener_state(
    state: str,
    *,
    expected_client: RingClient | None = None,
    generation: int | None = None,
) -> None:
    global _listener_state
    with _session_lock:
        if generation is None:
            generation = _active_client_generation
        if generation != _active_client_generation:
            return
        if expected_client is not None and (
            _client is not expected_client or expected_client._published_generation != generation
        ):
            return
        activity = getattr(_client, "recent_activity", None)
        if activity is not None:
            activity.connection(state == LISTENER_CONNECTED)
        if state == _listener_state:
            return
        _listener_state = state
        if state == LISTENER_CONNECTED:
            _credential_worker.submit(
                account_recovery.record_connection, datetime.now().astimezone()
            )
        callbacks = list(_connection_callbacks)
    from gi.repository import GLib

    for callback in callbacks:
        GLib.idle_add(_dispatch_connection_state, callback, state, generation)


def _dispatch_connection_state(callback, state: str, generation: int) -> bool:
    with _session_lock:
        if generation != _active_client_generation or state != _listener_state:
            return False
    try:
        callback(state)
    except Exception as exc:
        _log.debug("Connection-state callback error: %s", exc)
    return False


def logout_client(*, expected_client: RingClient | None = None) -> bool:
    """Clear local Ring authentication state and stop the active client."""
    global _active_client_generation, _client, _session_generation
    global _account_email_cache, _account_email_loaded
    with _alarm_command_lock, _session_lock:
        if expected_client is not None and _client is not expected_client:
            return False
        _session_generation += 1
        _active_client_generation = _session_generation
        generation = _active_client_generation
        client = _client
        _client = None
        if client is not None:
            invalidate_alarm = getattr(client, "_invalidate_alarm_state", None)
            if callable(invalidate_alarm):
                invalidate_alarm(generation)

            client_chimes = getattr(client, "_chimes", None)
            if client_chimes is not None:
                client_chimes.invalidate(generation)
            for name in ("_light_groups", "_lighting_actions", "_intercoms"):
                feature = getattr(client, name, None)
                if feature is not None:
                    feature.invalidate(generation)

        _account_email_cache = None
        _account_email_loaded = True
        cleared = _credential_worker.submit(_clear_account_credentials)

    _set_listener_state(LISTENER_OFFLINE, generation=generation)
    _stop_client_quietly(client)
    cleared.result()
    return True


def shutdown_client() -> None:
    """Invalidate session work and stop the active client without clearing secrets."""
    global _active_client_generation, _client, _session_generation
    with _alarm_command_lock, _session_lock:
        _session_generation += 1
        _active_client_generation = _session_generation
        generation = _active_client_generation
        client = _client
        _client = None
        if client is not None:
            invalidate_alarm = getattr(client, "_invalidate_alarm_state", None)
            if callable(invalidate_alarm):
                invalidate_alarm(generation)

            client_chimes = getattr(client, "_chimes", None)
            if client_chimes is not None:
                client_chimes.invalidate(generation)
            for name in ("_light_groups", "_lighting_actions", "_intercoms"):
                feature = getattr(client, name, None)
                if feature is not None:
                    feature.invalidate(generation)

    _set_listener_state(LISTENER_OFFLINE, generation=generation)
    _stop_client_quietly(client)


def init_client(
    username: str,
    password: str,
    otp_code: str | None = None,
    *,
    attempt: SignInAttempt | None = None,
) -> RingClient:
    """Authenticate and return a RingClient singleton.

    Raises ``ring_doorbell.Requires2FAError`` if the account requires 2FA
    and *otp_code* was not supplied.  Call again with the code to complete.
    Raises ``ring_doorbell.AuthenticationError`` on bad credentials.
    """
    if attempt is not None and attempt.cancelled():
        raise SessionSupersededError("Sign-in was dismissed")
    generation = _begin_session_operation()
    client = _new_session_candidate()
    try:
        client.authenticate(username, password, otp_code)
        prepare_history = getattr(client, "_prepare_history_identity", None)
        if callable(prepare_history):
            prepare_history(username=username)
        published, previous = _publish_session_candidate(client, generation, attempt)
    except BaseException:
        _stop_client_quietly(client)
        raise

    if not published:
        _stop_client_quietly(client)
        raise SessionSupersededError("A newer Ring login or logout completed")

    if previous is not client:
        _stop_client_quietly(previous)
    return client


def init_client_from_cache(
    *, on_retryable_error: Callable[[], None] | None = None, expected_generation: int | None = None
) -> RingClient | None:
    """Restore a RingClient from a cached token without re-authenticating.

    Returns None if no token cache exists or if the cached token is invalid.
    """
    with _session_lock:
        if expected_generation is not None and _session_generation != expected_generation:
            return None
        generation = _begin_session_operation()
    client = None
    try:
        token = _credential_worker.submit(_restorable_token).result()
        if token is None:
            return None
        client = _new_session_candidate()
        prepare_history = getattr(client, "_prepare_history_identity", None)
        if callable(prepare_history):
            prepare_history(profile=getattr(token, "history_profile", None))
        client.authenticate_from_token(dict(token))
        published, previous = _publish_session_candidate(client, generation)
        if not published:
            _stop_client_quietly(client)
            return None
        if previous is not client:
            _stop_client_quietly(previous)
        _log.info("Restored Ring session from cache")
        return client
    except Exception as exc:
        _stop_client_quietly(client)
        if is_ring_grant_rejected(exc):
            _log.warning("Ring rejected the saved refresh token — will require fresh login")
            _clear_rejected_cache_if_current(generation)
        else:
            _log.warning("Cache restore failed (%s) — keeping saved token", type(exc).__name__)
            with _session_lock:
                current = generation == _session_generation and _client is None
            if current and on_retryable_error is not None:
                on_retryable_error()
        return None


def start_client(client: RingClient) -> bool:
    """Start events only if *client* still owns the active session."""
    with _session_lock:
        if _client is not client:
            return False
        client.start()
        return True


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class RingClient:
    """Thin synchronous wrapper around the async ring-doorbell Ring object."""

    def __init__(
        self,
        token_updater: Callable[[dict], None] | None = None,
    ) -> None:
        self._ring = None
        self.camera_privacy = CameraPrivacy()
        self._privacy_future = None
        self._media_resources = set()
        self._media_resources_lock = threading.Lock()
        self._inventory_refresh_lock = asyncio.Lock()
        self._ancillary_task = None
        self._alarm_reconcile_lock = asyncio.Lock()
        self._alarm_inventory_version = 0
        self._nonempty_hub_families: set[str] = set()
        self._history_inventory_locations: frozenset[str] | None = None
        self._authenticated = False
        self._token_updater = token_updater or _save_token
        self._pending_auth_token: dict | None = None
        self._history_profile: str | None = None
        self._history_username: str | None = None
        self._local_alarm_history = None
        self._history_denied_locations: set[str] = set()
        self._history_access_suspended = False
        self._history_access_receipts: dict[str, float] = {}
        self._history_reconciled_locations: frozenset[str] | None = None
        self._history_reconcile_pending = False
        self._history_result_revisions: dict[str, int] = {}
        self._history_result_serial = 0
        self._defer_token_persistence = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_start_error: BaseException | None = None
        self._loop_thread: threading.Thread | None = None
        self._listener_future = None  # concurrent.futures.Future from run_coroutine_threadsafe
        self._alarm_future = None  # concurrent.futures.Future from run_coroutine_threadsafe
        self._alarm_stop_event: asyncio.Event | None = None
        self._alarm_service = None
        self._alarm_gateway = None
        self._ring_json_transport = None
        self._chimes = ChimeClientState(self, is_current=_is_active_client_generation)
        self._light_groups = LightGroupsClientState(self, is_current=_is_active_client_generation)
        self._intercoms = IntercomClientState(self, is_current=_is_active_client_generation)
        self._lighting_actions = LightingActions(self, is_current=_is_active_client_generation)
        self._alarm_history_service = None
        self._alarm_discovery_task = None
        self._alarm_discovery_at = None
        self._alarm_discovery_generation = None
        self._alarm_discovery_service = None
        self._alarm_event_reducer = AlarmEventReducer()
        self._alarm_event_buffer = AlarmEventBuffer()
        self._alarm_pending_revocations: set[str] = set()
        self._alarm_withdraw_all = False
        self._alarm_dispatch_pending = False
        self._alarm_notification_gap_count = 0
        self._alarm_closing_service = None
        self._alarm_close_task: asyncio.Task | None = None
        self._stop_event = threading.Event()
        self._preview = PreviewManager(self._stop_event)
        self._preview_tasks_lock = threading.Lock()
        self._preview_tasks = {}
        self._event_callbacks: list = []
        self.recent_activity = RecentCameraActivity()
        self._recent_camera_events: OrderedDict[tuple, float] = OrderedDict()
        self._alarm_callbacks: list = []
        self._alarm_snapshot_lock = threading.Lock()
        self._alarm_snapshot = empty_alarm_snapshot()
        # Retirement shares this fence with snapshot admission. Never acquire
        # the global session lock while holding the snapshot lock: publishing
        # a replacement client takes those locks in the opposite order.
        self._alarm_generation: int | None = None
        self._loop_lock = threading.Lock()
        self._last_device_update_at = 0.0
        self._published_generation: int | None = None
        self._event_credentials: dict[str, Any] | None = None
        self._event_credentials_loaded = False
        self._event_listener_revision = 0
        self._stopped = False

    # ------------------------------------------------------------------
    # Async event loop management
    # ------------------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Return the background loop, starting it if necessary."""
        with self._loop_lock:
            if self._stopped:
                raise RuntimeError("Ring client has been stopped")
            thread_alive = self._loop_thread is not None and self._loop_thread.is_alive()
            loop_ready = (
                self._loop is not None
                and not self._loop.is_closed()
                and self._loop.is_running()
                and thread_alive
            )
            if not loop_ready:
                ready = threading.Event()
                self._loop = None
                self._loop_start_error = None
                self._loop_thread = threading.Thread(
                    target=self._run_loop,
                    args=(ready,),
                    daemon=True,
                    name="ring-asyncio",
                )
                self._loop_thread.start()
                if not ready.wait(timeout=_LOOP_START_TIMEOUT):
                    raise RuntimeError("Ring asyncio loop did not start")
                if self._loop_start_error is not None:
                    raise RuntimeError(
                        "Ring asyncio loop failed to start"
                    ) from self._loop_start_error
                if self._loop is None:
                    raise RuntimeError("Ring asyncio loop started without an event loop")
            return self._loop

    def _run_loop(self, ready: threading.Event) -> None:
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
        except BaseException as exc:
            self._loop_start_error = exc
            ready.set()
            return

        # Signal readiness from inside the first loop iteration. Publishing the
        # loop before run_forever() starts leaves a narrow window where a
        # thread-safe submission can be queued without waking the selector.
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
        finally:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def _run(self, coro) -> Any:
        """Submit *coro* to the background loop and block until it completes."""
        future = self.submit(coro)
        try:
            return future.result(timeout=_DEFAULT_CALL_TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError("Ring API request timed out") from None

    def _run_preview(self, coro, cancel_event: threading.Event | None = None) -> bytes | None:
        """Cancel the actual async preview when its requesting view is retired."""
        if cancel_event is None:
            # Preserve the ordinary submission path for existing callers and
            # injected clients. The async preview scope still has its deadline.
            return self._run(coro)
        if cancel_event.is_set():
            coro.close()
            return None
        future = self.submit(coro)
        deadline = time.monotonic() + _PREVIEW_CALL_TIMEOUT
        while True:
            if cancel_event.is_set() or time.monotonic() >= deadline:
                future.cancel()
                return None
            try:
                result = future.result(timeout=min(0.05, max(0.001, deadline - time.monotonic())))
            except concurrent.futures.TimeoutError:
                if future.done():
                    return None
                continue
            except concurrent.futures.CancelledError:
                return None
            # Completion and view retirement can arrive in the same interval.
            return None if cancel_event.is_set() else result

    def submit(self, coro) -> concurrent.futures.Future:
        """Submit *coro* to the Ring asyncio loop and return its Future."""
        try:
            loop = self._ensure_loop()
            return asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            raise

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def authenticate(self, username: str, password: str, otp_code: str | None = None) -> None:
        """Authenticate with Ring.

        Raises ``Requires2FAError`` if 2FA is required; call again with the
        OTP to complete.  Raises ``AuthenticationError`` on bad credentials.
        """
        self._run(self._async_authenticate(username, password, otp_code))

    def authenticate_from_token(self, token: dict) -> None:
        """Restore session from an already-loaded OAuth token."""
        self._run(self._async_authenticate_from_token(token))

    def refresh_session_token(self) -> None:
        """Refresh the saved OAuth token and reload Ring account data."""
        if self._ring is None:
            raise RuntimeError("Not signed in to Ring")
        self._run(self._async_refresh_session_token())
        # The account refresh can succeed while an independent event task has
        # exited. Repair only missing tasks and only for the current account.
        if self._published_generation is not None and not start_client(self):
            raise SessionSupersededError("The Ring session changed during refresh")

    async def _async_authenticate(self, username: str, password: str, otp_code: str | None) -> None:
        from ring_doorbell import Auth, Ring

        self._authenticated = False
        self._ring = None
        self.camera_privacy.invalidate()
        self._pending_auth_token = None

        # Always do a fresh OAuth exchange — never shortcut via the cache on an
        # explicit sign-in.  Pass None for the token so ring-doorbell doesn't
        # try to reuse a stale cached credential.
        auth = Auth(_APP_USER_AGENT, None, self._capture_auth_token)
        _install_serialized_auth_refresh(auth)

        try:
            # May raise Requires2FAError or AuthenticationError — let propagate.
            token = await auth.async_fetch_token(username, password, otp_code)
            if self._pending_auth_token is None:
                self._capture_auth_token(token)

            ring = Ring(auth)
            _install_device_inventory_refresh(ring)
            _log.debug(
                "OAuth token obtained — hardware_id=%s user_agent=%s",
                auth.get_hardware_id(),
                _APP_USER_AGENT,
            )
            await self._async_read_devices(ring)
            self._finish_authentication(auth, ring)
            self._schedule_ancillary_refresh(ring)
            _log.info(
                "Ring authenticated — %d device(s) found",
                len(ring.devices().all_devices),
            )
        except BaseException:
            self._pending_auth_token = None
            await self._close_auth(auth)
            raise

    async def _async_authenticate_from_token(self, token: dict) -> None:
        from ring_doorbell import Auth, Ring

        self._authenticated = False
        self._ring = None
        self.camera_privacy.invalidate()
        self._pending_auth_token = None
        auth = Auth(_APP_USER_AGENT, token, self._capture_auth_token)
        _install_serialized_auth_refresh(auth)

        try:
            ring = Ring(auth)
            _install_device_inventory_refresh(ring)

            # A cached token that expired (and whose refresh failed) raises
            # AuthenticationError here — let it propagate so init_client_from_cache()
            # can delete the stale secret.
            await self._async_read_devices(ring)
            self._finish_authentication(auth, ring)
            self._schedule_ancillary_refresh(ring)
        except BaseException:
            self._pending_auth_token = None
            await self._close_auth(auth)
            raise

    def _capture_auth_token(self, token: dict) -> None:
        self._pending_auth_token = dict(token)

    def _finish_authentication(self, auth, ring) -> None:
        if self._defer_token_persistence:
            auth.token_updater = self._capture_auth_token
        else:
            if self._pending_auth_token is not None:
                self._token_updater(self._pending_auth_token)
                self._pending_auth_token = None
            auth.token_updater = self._token_updater
        self._ring = ring
        self._authenticated = True

    def _defer_auth_token_persistence(self) -> None:
        self._defer_token_persistence = True

    def _activate_auth_token_persistence(
        self,
        token_updater: Callable[[dict], None],
    ) -> None:
        if not self._authenticated or self._ring is None:
            raise RuntimeError("Cannot publish an unauthenticated Ring client")
        if self._pending_auth_token is not None:
            _persist_token(self, self._pending_auth_token)
            self._pending_auth_token = None
        self._token_updater = token_updater
        self._ring.auth.token_updater = token_updater

    @staticmethod
    async def _close_auth(auth) -> None:
        try:
            await auth.async_close()
        except Exception as exc:
            _log.debug("Ring auth close failed: %s", exc)

    async def _async_refresh_session_token(self) -> None:
        if self._ring is None:
            raise RuntimeError("Not signed in to Ring")

        await self._ring.auth.async_refresh_tokens()
        await self._async_refresh_devices(None, -1)

    def _record_alarm_membership(self, devices, seeds):
        # Providers may omit an unused family. A family observed with hubs must
        # be explicitly read before a later observation can remove its locations.
        if seeds is not None and isinstance(devices, Mapping):
            if self._nonempty_hub_families - devices.keys():
                seeds = None
            else:
                self._nonempty_hub_families = {
                    family for family in _ALARM_HUB_FAMILIES if devices.get(family)
                }
        # Saved locations can predate this session. Cleanup needs both families
        # and a snapshot matching this specific complete observation.
        with self._alarm_snapshot_lock:
            self._history_inventory_locations = (
                frozenset(seed.location_id for seed in seeds)
                if seeds is not None
                and isinstance(devices, Mapping)
                and devices.keys() >= _ALARM_HUB_FAMILIES
                else None
            )
        return seeds

    async def _async_reconcile_alarm_discovery(self, version, *, read_error=None) -> None:
        service = self._alarm_service
        if service is None:
            return
        if read_error is not None and version == self._alarm_inventory_version:
            # One bounded, coalesced Alarm-only reread before treating a failed
            # general GET as a membership gap. Do not retry denied or throttled
            # reads. The new discovery owns reconciliation under its own version.
            from ring_doorbell import AuthenticationError

            cause = read_error.__cause__ or read_error
            if (
                not isinstance(read_error, AuthenticationError)
                and getattr(cause, "status", None) not in (401, 403, 429)
                and await self._async_refresh_alarm_discovery()
            ):
                return
        async with self._alarm_reconcile_lock:
            if version != self._alarm_inventory_version or service is not self._alarm_service:
                return
            seeds = None if read_error is not None else await self._async_alarm_location_seeds()
            if version == self._alarm_inventory_version and service is self._alarm_service:
                devices = getattr(self._ring, "_halo_alarm_hubs", None)
                seeds = self._record_alarm_membership(devices, seeds)
                if seeds is None:
                    service.beams.update_owners(None)
                await service.reconcile(seeds)
                self._queue_history_reconciliation(
                    self.get_alarm_snapshot(), self._published_generation
                )

    def _alarm_location_seeds(
        self,
        *,
        raw_locations: Mapping[object, object] | Iterable[object] | None = None,
    ) -> tuple[AlarmLocationSeed, ...] | None:
        return validated_alarm_seeds(getattr(self._ring, "_halo_alarm_hubs", None), raw_locations)

    async def _async_alarm_location_seeds(self) -> tuple[AlarmLocationSeed, ...] | None:
        seeds = self._alarm_location_seeds()
        if not seeds:
            return seeds
        ring = self._ring
        auth = getattr(ring, "auth", None)
        if auth is None:
            return seeds
        try:
            payload = await self._get_alarm_gateway().request_json(
                _RING_LOCATIONS_ENDPOINT,
                timeout=_ALARM_LOCATION_DISCOVERY_TIMEOUT,
            )
            return self._alarm_location_seeds(raw_locations=payload)
        except Exception:
            return seeds

    def _get_ring_json_transport(self):
        if self._ring_json_transport is None:
            if self._ring is None:
                raise RuntimeError("Not signed in to Ring")
            from halo_gtk.ring_json import RingJsonTransport

            self._ring_json_transport = RingJsonTransport(self._ring.auth)
        return self._ring_json_transport

    def _get_alarm_gateway(self):
        if self._alarm_gateway is None:
            if self._ring is None:
                raise RuntimeError("Not signed in to Ring")
            self._alarm_gateway = _RingAlarmRestGateway(
                self._ring.auth, transport=self._get_ring_json_transport()
            )
        return self._alarm_gateway

    def _get_alarm_history_service(self):
        from halo_gtk.alarm.history import AlarmHistoryService

        if self._alarm_history_service is None:
            self._alarm_history_service = AlarmHistoryService(self._get_alarm_gateway())
        return self._alarm_history_service

    def _prepare_history_identity(self, *, username=None, profile=None):
        self._history_username = username
        self._history_profile = profile if valid_history_profile(profile) else None

    def _bind_history_account(self):
        # The credential worker binds the freshly authenticated candidate.
        # An email cached for a different login is never an ownership credential.
        username, self._history_username = self._history_username, None
        if username is not None:
            try:
                self._history_profile = history_profile_for_account(username)
            except Exception:
                self._history_profile = None
                _log.warning("Optional local Alarm history account binding is unavailable")
        if self._history_profile is not None:
            self._local_alarm_history = LocalAlarmHistory(self._history_profile)

    def _require_history_account(self):
        if not _is_active_client_generation(self, self._published_generation):
            raise SessionSupersededError("Ring account changed. Reopen local history settings.")
        if self._local_alarm_history is None:
            raise LocalHistoryError(
                "Saved history requires an account-bound sign-in. Sign out and sign in "
                "again when convenient, with Secret Service available. Live Alarm still works."
            )
        return self._local_alarm_history

    def local_history_preferences(self):
        try:
            store, guard = self._history_operation()
            value = store.preferences(guard=guard)
            with guard():
                return value
        except LocalHistoryError as exc:
            return {"available": False, "days": 0, "reason": str(exc)}

    def set_local_history_retention(self, days):
        store, guard = self._history_operation()
        store.set_retention(days, guard=guard)
        with guard():
            return None

    def clear_local_alarm_history(self):
        store, guard = self._history_operation()
        store.clear(guard=guard)
        with guard():
            return None

    def _history_operation(self, **requirements):
        with _session_lock:
            store = self._require_history_account()
            guard = partial(
                self._history_commit_guard, store, self._published_generation, **requirements
            )
        with guard():
            return store, guard

    @contextlib.contextmanager
    def _history_commit_guard(
        self, store, generation, *, location=None, membership=None, revision=None
    ):
        # Bulk I/O is prepared under the private file lock. Only replace/unlink
        # and result admission need this brief session/state fence; no fsync here.
        with _session_lock, self._alarm_snapshot_lock:
            if (
                not _is_active_client_generation(self, generation)
                or self._local_alarm_history is not store
            ):
                raise SessionSupersededError("Ring session changed")
            if location is not None and not self._history_location_allowed(location):
                raise LocalHistoryError(
                    "Saved history needs recent permission verification for this location. "
                    "Choose Ring cloud and Refresh, then return to Saved locally."
                )
            if membership is not None and membership != self._history_membership():
                raise LocalHistoryError("Alarm location access changed during local cleanup")
            if (
                revision is not None
                and self._history_result_revisions.get(revision[0]) != revision[1]
            ):
                raise LocalHistoryError("A newer history response replaced this local operation")
            yield

    def _history_membership(self):
        snapshot = self._alarm_snapshot
        if snapshot.generation != self._published_generation or snapshot.status not in {
            AlarmServiceStatus.ONLINE,
            AlarmServiceStatus.DEGRADED,
            AlarmServiceStatus.NO_SYSTEM,
        }:
            return None
        locations = frozenset(location.location_id for location in snapshot.locations)
        if locations != self._history_inventory_locations:
            return None
        return locations - self._history_denied_locations

    def _history_location_allowed(self, location_id):
        snapshot = self._alarm_snapshot
        location = snapshot.find_location(location_id)
        received = self._history_access_receipts.get(location_id)
        return (
            snapshot.generation == self._published_generation
            and not self._history_access_suspended
            and snapshot.status in {AlarmServiceStatus.ONLINE, AlarmServiceStatus.DEGRADED}
            and location is not None
            and location.connection is AlarmConnectionStatus.ONLINE
            and received is not None
            and 0 <= alarm_monotonic_time() - received < _LOCAL_HISTORY_ACCESS_TTL
            and location_id not in self._history_denied_locations
        )

    def saved_alarm_history(self, location_id):
        store, guard = self._history_operation(location=location_id)
        result = store.load(location_id, guard=guard)
        with guard():
            return result

    def saved_alarm_history_available(self, location_id):
        """Cheap presentation fence; never reads storage or sends a Ring request."""
        with _session_lock, self._alarm_snapshot_lock:
            return (
                _is_active_client_generation(self, self._published_generation)
                and self._local_alarm_history is not None
                and self._history_location_allowed(location_id)
            )

    def alarm_history_result_available(self, location_id):
        """Fence queued cloud rows after a newer denial, without requiring opt-in storage."""
        with _session_lock, self._alarm_snapshot_lock:
            return _is_active_client_generation(
                self, self._published_generation
            ) and self._history_location_allowed(location_id)

    def _admit_local_history_result(self, result, generation):
        from halo_gtk.alarm.history import AlarmHistoryPage, AlarmHistoryStatus

        if not isinstance(result, AlarmHistoryPage):
            return None
        with _session_lock, self._alarm_snapshot_lock:
            if not _is_active_client_generation(self, generation):
                raise SessionSupersededError("Ring session changed")
            store = self._local_alarm_history
            self._history_result_serial += 1
            version = self._history_result_serial
            self._history_result_revisions[result.location_id] = version
            if result.status is AlarmHistoryStatus.AUTHENTICATION_REQUIRED:
                self._history_access_suspended = True
                self._history_access_receipts.clear()
                return None
            if result.status is AlarmHistoryStatus.PERMISSION_DENIED:
                self._history_denied_locations.add(result.location_id)
                self._history_access_receipts.pop(result.location_id, None)
                self._history_reconciled_locations = None
                return (store, True, (result.location_id, version)) if store is not None else None
            if not result.from_cache and result.status in {
                AlarmHistoryStatus.READY,
                AlarmHistoryStatus.PARTIAL,
                AlarmHistoryStatus.EMPTY,
            }:
                self._history_access_suspended = False
                self._history_denied_locations.discard(result.location_id)
                self._history_access_receipts[result.location_id] = alarm_monotonic_time()
            if store is not None and self._history_location_allowed(result.location_id):
                return store, False, (result.location_id, version)
            return None

    def _save_local_history_result(self, result, generation, *, admitted=None):
        action = (
            admitted
            if admitted is not None
            else self._admit_local_history_result(result, generation)
        )
        if action is None:
            return result
        store, denied, revision = action
        guard = partial(
            self._history_commit_guard,
            store,
            generation,
            revision=revision,
            location=None if denied else result.location_id,
        )
        if denied:
            try:
                store.clear(result.location_id, guard=guard)
            except (OSError, ValueError, LocalHistoryError):
                _log.warning("Revoked local Alarm history could not be removed")
            return result
        return store.annotate_save(result, guard=guard)

    def _queue_history_reconciliation(self, snapshot, generation):
        with _session_lock, self._alarm_snapshot_lock:
            membership = self._history_membership()
            if (
                not _is_active_client_generation(self, generation)
                or self._local_alarm_history is None
                or membership is None
                or membership == self._history_reconciled_locations
                or self._history_reconcile_pending
            ):
                return
            if not _LOCAL_HISTORY_WORKERS.acquire(blocking=False):
                return
            self._history_reconcile_pending = True

        def worker():
            try:
                self._reconcile_local_history(snapshot, generation)
            finally:
                _LOCAL_HISTORY_WORKERS.release()
                with _session_lock, self._alarm_snapshot_lock:
                    self._history_reconcile_pending = False
                    latest = self._alarm_snapshot
                    changed = self._history_membership() != membership
                if changed:
                    self._queue_history_reconciliation(latest, generation)

        try:
            threading.Thread(target=worker, daemon=True, name="local-history-cleanup").start()
        except Exception:
            _LOCAL_HISTORY_WORKERS.release()
            with self._alarm_snapshot_lock:
                self._history_reconcile_pending = False

    def _reconcile_local_history(self, snapshot, generation):
        if snapshot.status not in {
            AlarmServiceStatus.ONLINE,
            AlarmServiceStatus.DEGRADED,
            AlarmServiceStatus.NO_SYSTEM,
        }:
            return
        with _session_lock, self._alarm_snapshot_lock:
            if (
                not _is_active_client_generation(self, generation)
                or {location.location_id for location in self._alarm_snapshot.locations}
                != {location.location_id for location in snapshot.locations}
                or self._local_alarm_history is None
                or self._history_membership() is None
            ):
                return
            locations = {location.location_id for location in snapshot.locations}
            self._history_denied_locations.intersection_update(locations)
            self._history_access_receipts = {
                identity: received
                for identity, received in self._history_access_receipts.items()
                if identity in locations
            }
            self._history_result_revisions = {
                identity: revision
                for identity, revision in self._history_result_revisions.items()
                if identity in locations
            }
            allowed = frozenset(locations - self._history_denied_locations)
            if allowed == self._history_reconciled_locations:
                return
            store = self._local_alarm_history
            guard = partial(self._history_commit_guard, store, generation, membership=allowed)
        try:
            if store.path.exists():
                store.retain_locations(allowed, guard=guard)
            with guard():
                self._history_reconciled_locations = allowed
        except (OSError, ValueError, LocalHistoryError, SessionSupersededError):
            _log.warning("Local Alarm history location reconciliation is unavailable")

    def alarm_history(self, location_id, *, offset=0, limit=50, cancel_event=None, force=False):
        """Bounded worker-thread history API; cancellation reaches the coroutine."""
        coro = self._async_alarm_history(location_id, offset=offset, limit=limit, force=force)
        if cancel_event is not None and cancel_event.is_set():
            coro.close()
            raise concurrent.futures.CancelledError
        future = self.submit(coro)
        deadline = time.monotonic() + 31
        while True:
            if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline:
                future.cancel()
                raise concurrent.futures.CancelledError
            try:
                return future.result(timeout=0.05)
            except concurrent.futures.TimeoutError:
                if future.done():
                    return future.result()

    async def _async_alarm_history(self, location_id, *, offset=0, limit=50, force=False):
        generation = self._published_generation
        self._require_alarm_location(location_id, generation)
        result = await self._get_alarm_history_service().fetch_page(
            location_id, offset=offset, limit=limit, force=force
        )
        self._require_alarm_location(location_id, generation)
        action = self._admit_local_history_result(result, generation)

        def publish(value):
            self._require_alarm_location(location_id, generation)
            if action is None:
                return value
            store, denied, revision = action
            with self._history_commit_guard(
                store,
                generation,
                revision=revision,
                location=None if denied else location_id,
            ):
                return value

        if action is None:
            return publish(result)
        if not _LOCAL_HISTORY_WORKERS.acquire(blocking=False):
            return publish(
                replace(
                    result,
                    message=result.message + " Local history is busy; this response was not saved.",
                )
            )

        future = concurrent.futures.Future()

        def persist():
            try:
                value = self._save_local_history_result(result, generation, admitted=action)
                with contextlib.suppress(concurrent.futures.InvalidStateError):
                    future.set_result(value)
            except Exception as exc:
                with contextlib.suppress(concurrent.futures.InvalidStateError):
                    future.set_exception(exc)
            finally:
                _LOCAL_HISTORY_WORKERS.release()

        try:
            threading.Thread(target=persist, daemon=True, name="local-history-save").start()
        except Exception:
            _LOCAL_HISTORY_WORKERS.release()
            return publish(
                replace(result, message=result.message + " Local history could not be saved.")
            )
        result = await asyncio.wrap_future(future)
        return publish(result)

    def _require_alarm_location(self, location_id, generation):
        if not _is_active_client_generation(self, generation):
            raise SessionSupersededError("Ring session changed")
        if self.get_alarm_snapshot().find_location(location_id) is None:
            raise RuntimeError("Alarm location unavailable")

    async def _async_refresh_alarm_discovery(self):
        """Refresh Alarm-only ownership/discovery without mutating camera SDK data."""
        generation = self._published_generation
        service = self._alarm_service
        if service is None or not _is_active_client_generation(self, generation):
            return False
        now = alarm_monotonic_time()
        if (
            self._alarm_discovery_generation == generation
            and self._alarm_discovery_service is service
            and self._alarm_discovery_at is not None
            and 0 <= now - self._alarm_discovery_at < 5
        ):
            return True
        task = self._alarm_discovery_task
        if task is None or task.done():
            task = asyncio.create_task(self._async_read_alarm_discovery())
            self._alarm_discovery_task = task
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    async def _async_read_alarm_discovery(self):
        generation = self._published_generation
        service = self._alarm_service
        if service is None or not _is_active_client_generation(self, generation):
            return False
        self._alarm_inventory_version += 1
        version = self._alarm_inventory_version
        self._alarm_discovery_at = None
        devices = None
        service.beams.update_owners(None)
        try:
            async with asyncio.timeout(12):
                gateway = self._get_alarm_gateway()
                async with asyncio.TaskGroup() as group:
                    device_task = group.create_task(gateway.request_json(DEVICES_ENDPOINT))
                    location_task = group.create_task(gateway.request_json(LOCATIONS_ENDPOINT))
                devices, locations = device_task.result(), location_task.result()
                seeds = validated_alarm_seeds(devices, locations)
        except Exception:
            seeds = None
        async with self._alarm_reconcile_lock:
            if (
                version != self._alarm_inventory_version
                or not _is_active_client_generation(self, generation)
                or service is not self._alarm_service
            ):
                return False
            seeds = self._record_alarm_membership(devices, seeds)
            await service.reconcile(seeds)
            self._queue_history_reconciliation(self.get_alarm_snapshot(), generation)
            if (
                seeds is None
                or version != self._alarm_inventory_version
                or not _is_active_client_generation(self, generation)
                or service is not self._alarm_service
            ):
                return False
            self._alarm_discovery_at = alarm_monotonic_time()
            self._alarm_discovery_generation = generation
            self._alarm_discovery_service = service
            service.beams.update_owners(devices.get("beams_bridges", []))
            return True

    def refresh_alarm(self, location_id=None):
        return self.submit(self._async_refresh_alarm(location_id))

    async def _async_refresh_alarm(self, location_id=None):
        generation = self._published_generation
        if not _is_active_client_generation(self, generation):
            raise SessionSupersededError("Ring session changed")
        service = self._alarm_service
        if service is None:
            raise RuntimeError("Alarm service unavailable")
        discovery_ok = await self._async_refresh_alarm_discovery()
        result = await service.refresh(location_id)
        if not discovery_ok:
            return AlarmRefreshResult(AlarmRefreshStatus.INCOMPLETE, code="discovery-unavailable")
        if not _is_active_client_generation(self, generation):
            raise SessionSupersededError("Ring session changed")
        return result

    def prepare_alarm_mode(self, location_id):
        return self.submit(self._async_prepare_alarm_mode(location_id))

    async def _async_prepare_alarm_mode(self, location_id):
        generation = self._published_generation
        self._require_alarm_location(location_id, generation)
        service = self._alarm_service
        if service is None:
            raise RuntimeError("Alarm service unavailable")
        if not await self._async_refresh_alarm_discovery():
            return AlarmModePreparation(None, code="discovery-unavailable")
        self._require_alarm_location(location_id, generation)
        result = await service.prepare_mode(location_id)
        self._require_alarm_location(location_id, generation)
        return result

    def request_keypad_brightness(
        self, location_id, asset_id, zid, brightness, *, expected_revision, intent
    ):
        return self.submit(
            self._async_keypad_brightness(
                location_id, asset_id, zid, brightness, expected_revision, intent
            )
        )

    async def _async_keypad_brightness(
        self, location_id, asset_id, zid, brightness, revision, intent
    ):
        from halo_gtk.alarm.keypads import KeypadResult

        generation = self._published_generation
        self._require_alarm_location(location_id, generation)
        service = self._alarm_service
        if service is None or not await self._async_refresh_alarm_discovery():
            return KeypadResult("rejected", "discovery-unavailable")
        self._require_alarm_location(location_id, generation)
        if service is not self._alarm_service:
            return KeypadResult("rejected", "session-changed")
        return await service.keypads.request(
            location_id, asset_id, zid, brightness, revision=revision, intent=intent
        )

    def get_beams_snapshot(self):
        from halo_gtk.alarm.beams import BeamsSnapshot

        service = self._alarm_service
        if service is None:
            return BeamsSnapshot(self.get_alarm_snapshot().generation)
        return service.beams.snapshot.current(
            alarm_monotonic_time(), getattr(self._lighting_actions, "revision", -1)
        )

    def request_beams_light(
        self, location_id, asset_id, zid, duration, *, expected_revision, intent
    ):
        return self.submit(
            self._async_beams_light(location_id, asset_id, zid, duration, expected_revision, intent)
        )

    def cancel_beams_intent(self, intent):
        intent.cancel()

    async def _async_beams_light(self, location_id, asset_id, zid, duration, revision, intent):
        from halo_gtk.alarm.beams import BeamsResult

        lighting = self._lighting_actions
        reservation = lighting.try_acquire()
        if reservation is None:
            return BeamsResult("rejected", "lighting-busy")
        try:
            # Bound discovery and device confirmation together; no queued send.
            async with asyncio.timeout(22):
                generation = self._published_generation
                self._require_alarm_location(location_id, generation)
                service = self._alarm_service
                if service is None or not await self._async_refresh_alarm_discovery():
                    return BeamsResult("rejected", "discovery-unavailable")
                self._require_alarm_location(location_id, generation)
                lighting.admission(reservation)
                if service is not self._alarm_service:
                    return BeamsResult("rejected", "session-changed")
                return await service.beams.request(
                    location_id,
                    asset_id,
                    zid,
                    duration,
                    revision=revision,
                    intent=intent,
                    reservation=reservation,
                )
        finally:
            lighting.release(reservation)

    def _create_alarm_service(
        self,
        generation: int,
        locations: Iterable[AlarmLocationSeed] | None,
    ):
        from halo_gtk.alarm.service import RingAlarmService

        ring = self._ring
        if ring is None:
            raise RuntimeError("Not signed in to Ring")
        return RingAlarmService(
            self._get_alarm_gateway(),
            locations,
            self._on_alarm_snapshot,
            generation=generation,
            command_admission=partial(self._alarm_command_admission, generation),
            lighting_actions=self._lighting_actions,
        )

    @contextlib.contextmanager
    def _alarm_command_admission(self, generation: int):
        """Exclude session invalidation across the single Alarm socket write."""
        with _alarm_command_lock:
            if not _is_active_client_generation(self, generation):
                raise AlarmCommandSupersededError
            yield

    async def _async_run_alarm(self, generation: int) -> None:
        if not _is_active_client_generation(self, generation) or self._stop_event.is_set():
            return
        stop_event = asyncio.Event()
        self._alarm_stop_event = stop_event

        service = None
        try:
            locations = await self._async_alarm_location_seeds()
            if not _is_active_client_generation(self, generation) or self._stop_event.is_set():
                return
            locations = self._record_alarm_membership(
                getattr(self._ring, "_halo_alarm_hubs", None), locations
            )
            service = self._create_alarm_service(generation, locations)
            self._alarm_service = service
            await service.run(stop_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Alarm is independent of camera FCM and media. Do not let a
            # compatibility failure tear down the authenticated Ring client.
            _log.warning("Ring Alarm service stopped unexpectedly (%s)", type(exc).__name__)
            self._publish_alarm_error(generation)
        finally:
            try:
                if service is not None:
                    await self._async_close_alarm_service(service)
            except Exception as exc:
                _log.debug("Ring Alarm close failed (%s)", type(exc).__name__)
            finally:
                if self._alarm_service is service:
                    self._alarm_service = None
                if self._alarm_stop_event is stop_event:
                    self._alarm_stop_event = None

    async def _async_close_alarm_service(self, service) -> None:
        """Share one close operation across runner cancellation and client teardown."""
        task = self._alarm_close_task
        if task is None or self._alarm_closing_service is not service:
            task = asyncio.create_task(service.close(), name="ring-alarm-close")
            self._alarm_close_task = task
            self._alarm_closing_service = service
        try:
            await asyncio.shield(task)
        finally:
            if task.done() and self._alarm_close_task is task:
                self._alarm_close_task = None
                self._alarm_closing_service = None

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated and self._ring is not None

    @property
    def all_devices(self) -> list:
        if self._ring is None:
            return []
        return list(self._ring.devices().all_devices)

    def get_alarm_snapshot(self) -> AlarmAccountSnapshot:
        """Return the latest immutable Ring Alarm account snapshot."""
        with self._alarm_snapshot_lock:
            return self._alarm_snapshot

    def get_chime_snapshot(self):
        """Return cached immutable state without starting account traffic."""
        return self._chimes.snapshot()

    def get_intercom_snapshot(self):
        return self._intercoms.snapshot()

    def add_intercom_callback(self, callback):
        self._intercoms.add_callback(callback)

    def remove_intercom_callback(self, callback):
        self._intercoms.remove_callback(callback)

    def refresh_intercoms(self, *, force=False):
        return self.submit(self._intercoms.refresh(force=force))

    def request_intercom_unlock(self, api_id, *, expected_revision, intent_id):
        return self.submit(
            self._intercoms.command(api_id, expected_revision=expected_revision, intent=intent_id)
        )

    def acknowledge_intercom_request(self, api_id, operation_id):
        return self.submit(self._intercoms.acknowledge(api_id, operation_id))

    @staticmethod
    def cancel_intercom_intent(intent):
        IntercomClientState.cancel_intent(intent)

    def get_light_group_snapshot(self):
        """Return cached lighting state without starting network work."""
        return self._light_groups.snapshot()

    def add_light_group_callback(self, callback):
        self._light_groups.add_callback(callback)

    def remove_light_group_callback(self, callback):
        self._light_groups.remove_callback(callback)

    def refresh_light_locations(self, *, force=False):
        return self.submit(self._light_groups.read("refresh_locations", force=force))

    def refresh_light_groups(self, location_id, *, force=False):
        return self.submit(self._light_groups.read("refresh_groups", location_id, force=force))

    def refresh_light_group_details(self, location_id, group_id, *, force=False):
        return self.submit(
            self._light_groups.read("refresh_details", location_id, group_id, force=force)
        )

    def request_light_group_lights(
        self, location_id, group_id, on, *, duration, expected_revision, intent_id
    ):
        return self.submit(
            self._light_groups.command(
                location_id,
                group_id,
                on,
                duration=duration,
                expected_revision=expected_revision,
                intent=intent_id,
            )
        )

    @staticmethod
    def cancel_light_group_intent(intent_id):
        LightGroupsClientState.cancel_intent(intent_id)

    def camera_light_command(self, device, on):
        """Build an owned, bounded camera-light coroutine for this client's loop."""
        return self._lighting_actions.camera_light(device, on)

    def add_chime_callback(self, callback):
        self._chimes.add_callback(callback)

    def remove_chime_callback(self, callback):
        self._chimes.remove_callback(callback)

    def refresh_chimes(self, *, force=False):
        return self.submit(self._chimes.refresh(force=force))

    def refresh_chime_details(self, api_id, *, force=False):
        return self.submit(self._chimes.refresh_details(api_id, force=force))

    def request_chime_volume(self, api_id, value, *, expected_revision, intent_id):
        return self.submit(
            self._chimes.command(
                api_id, value, expected_revision=expected_revision, intent=intent_id
            )
        )

    def request_chime_test_sound(self, api_id, kind, *, expected_revision, intent_id):
        return self.submit(
            self._chimes.command(
                api_id, kind, expected_revision=expected_revision, intent=intent_id, sound=True
            )
        )

    def acknowledge_chime_sound_finished(self, api_id, operation_id):
        return self.submit(self._chimes.acknowledge(api_id, operation_id))

    def request_chime_setting(self, api_id, setting, value, *, expected_revision, intent_id):
        return self.submit(
            self._chimes.command(
                api_id,
                value,
                expected_revision=expected_revision,
                intent=intent_id,
                setting=setting,
            )
        )

    @staticmethod
    def cancel_chime_intent(intent_id):
        ChimeClientState.cancel_intent(intent_id)

    def _initialize_alarm_generation(self, generation: int) -> None:
        with self._alarm_snapshot_lock:
            self._alarm_generation = generation
            self._alarm_snapshot = empty_alarm_snapshot(generation)
            self._alarm_dispatch_pending = False
            self._alarm_pending_revocations.clear()
            self._alarm_withdraw_all = False
            self._alarm_event_buffer.clear()
            self._alarm_event_reducer.clear()
            self._alarm_notification_gap_count = 0

    def _invalidate_alarm_state(self, generation: int) -> None:
        retired_generation = self.get_alarm_snapshot().generation
        self._initialize_alarm_generation(generation)
        self._alarm_callbacks.clear()
        discovery = self._alarm_discovery_task
        if discovery is not None and not discovery.done():
            loop = discovery.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(discovery.cancel)
        self._alarm_discovery_at = None
        self._alarm_discovery_generation = None
        self._alarm_discovery_service = None
        with self._alarm_snapshot_lock:
            self._alarm_event_buffer.clear()
            self._alarm_event_reducer.clear()
            self._alarm_dispatch_pending = False
            self._alarm_notification_gap_count = 0
        history = self._alarm_history_service
        if history is not None:
            history.clear()
        from gi.repository import GLib

        from halo_gtk.notifications import withdraw_alarm_notifications

        GLib.idle_add(
            lambda: (withdraw_alarm_notifications(generation=retired_generation), False)[1]
        )

    def _publish_alarm_error(self, generation: int) -> None:
        with self._alarm_snapshot_lock:
            current = self._alarm_snapshot
        locations = (
            tuple(
                replace(
                    location,
                    can_set_mode=False,
                    command_unavailable_reason="service-failed",
                )
                for location in current.locations
            )
            if current.generation == generation
            else ()
        )
        revision = current.revision + 1 if current.generation == generation else 1
        self._on_alarm_snapshot(
            AlarmAccountSnapshot(
                generation=generation,
                revision=revision,
                status=AlarmServiceStatus.ERROR,
                locations=locations,
                updated_at=time.time(),
                error_code="service-failed",
            )
        )

    def get_alarm_notification_gap_count(self):
        with self._alarm_snapshot_lock:
            return self._alarm_notification_gap_count

    def add_alarm_callback(self, callback) -> None:
        """Register a GTK-thread callback for immutable Alarm snapshots."""
        if callback not in self._alarm_callbacks:
            self._alarm_callbacks.append(callback)

    def remove_alarm_callback(self, callback) -> None:
        """Remove a previously registered Alarm snapshot callback."""
        with contextlib.suppress(ValueError):
            self._alarm_callbacks.remove(callback)

    def request_alarm_mode(
        self,
        location_id: str,
        target: AlarmMode,
        *,
        expected_revision: int,
        bypass_ids: Iterable[str] = (),
        approval_id: str | None = None,
    ) -> concurrent.futures.Future[AlarmCommandResult]:
        """Submit one confirmed Alarm mode request without blocking GTK."""
        return self.submit(
            self._async_request_alarm_mode(
                location_id,
                target,
                expected_revision=expected_revision,
                bypass_ids=bypass_ids,
                approval_id=approval_id,
            )
        )

    async def _async_request_alarm_mode(
        self,
        location_id: str,
        target: AlarmMode,
        *,
        expected_revision: int,
        bypass_ids: Iterable[str],
        approval_id: str | None = None,
    ) -> AlarmCommandResult:
        generation = self._published_generation
        if not _is_active_client_generation(self, generation):
            raise SessionSupersededError("Ring session was superseded before Alarm command")
        service = self._alarm_service
        if service is None:
            raise RuntimeError("Ring Alarm service is not running")
        kwargs = {"bypass_zids": bypass_ids, "expected_revision": expected_revision}
        if approval_id is not None:
            kwargs["approval_id"] = approval_id
        result = await service.request_mode(location_id, target, **kwargs)
        if not _is_active_client_generation(self, generation):
            raise SessionSupersededError("Ring session was superseded during Alarm command")
        return result

    def refresh_devices(
        self,
        families: set[str] | frozenset[str] | None = None,
        *,
        max_age_seconds: int = _DEVICE_REFRESH_TTL,
    ) -> list:
        """Refresh Ring account data and return devices, optionally filtered by family."""
        if self._ring is None:
            return []
        return self._run(self._async_refresh_devices(families, max_age_seconds))

    async def _async_refresh_devices(
        self,
        families: set[str] | frozenset[str] | None,
        max_age_seconds: int = _DEVICE_REFRESH_TTL,
    ) -> list:
        async with self._inventory_refresh_lock:
            if privacy_time() - self._last_device_update_at > max_age_seconds:
                await self._async_read_devices(self._ring)
                self._schedule_ancillary_refresh(self._ring)
        devices = list(self._ring.devices().all_devices)
        if families is None:
            return devices
        return [
            device for device in devices if (getattr(device, "family", None) or "other") in families
        ]

    async def _async_read_devices(self, ring) -> None:
        lighting_revision = self._lighting_actions.revision
        self._alarm_inventory_version += 1
        version = self._alarm_inventory_version
        self._alarm_discovery_at = None
        previous_hubs = getattr(ring, "_halo_alarm_hubs", None)
        try:
            await ring.async_update_devices()
            self._record_camera_privacy_receipt(lighting_revision, ring=ring)
        except Exception as exc:
            # The adapter retains fresh hub rows before processing other
            # families. An unrelated parsing error must not drop a live hub.
            received = getattr(ring, "_halo_alarm_hubs", None) is not previous_hubs
            await self._async_reconcile_alarm_discovery(
                version, read_error=None if received else exc
            )
            raise
        await self._async_reconcile_alarm_discovery(version)

    def _schedule_ancillary_refresh(self, ring) -> None:
        if self._ancillary_task is None or self._ancillary_task.done():
            self._ancillary_task = asyncio.create_task(self._refresh_ancillary_data(ring))

    async def _refresh_ancillary_data(self, ring) -> None:
        async def refresh(name):
            try:
                async with asyncio.timeout(30):
                    await getattr(ring, name)()
            except Exception as exc:
                _log.debug("Ancillary Ring data refresh failed (%s)", type(exc).__name__)

        async with asyncio.TaskGroup() as group:
            group.create_task(refresh("async_update_dings"))
            group.create_task(refresh("async_update_groups"))

    def _record_camera_privacy_receipt(self, lighting_revision=None, *, ring=None) -> None:
        # Called in the Ring loop immediately after a successful GET. A cached
        # inventory read must never extend the privacy freshness deadline.
        received_at = privacy_time()
        devices = (self._ring if ring is None else ring).devices().all_devices
        cameras = [
            device for device in devices if getattr(device, "family", None) in CAMERA_FAMILIES
        ]
        self.camera_privacy.observe(ring_privacy_receipt(cameras, received_at))
        self._last_device_update_at = received_at
        if type(lighting_revision) is int:
            from halo_gtk.camera_lighting import camera_lighting_receipt

            self._lighting_actions.observe(
                camera_lighting_receipt(
                    cameras, received_at=self._last_device_update_at, revision=lighting_revision
                )
            )

    async def _async_refresh_camera_privacy(self) -> None:
        while self._preview_is_current():
            try:
                async with asyncio.timeout(30):
                    await self._async_refresh_devices(None, 60)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The last successful receipt expires naturally; errors and
                # partially updated SDK attributes cannot grant permission.
                _log.debug("Camera privacy refresh failed: %s", exc)
            await asyncio.sleep(30)

    async def _async_camera_privacy_setting(
        self, device, desired: bool, *, wanted: Callable[[], bool] = lambda: True
    ) -> bool:
        # Share the inventory admission lock so an older in-flight GET cannot
        # restore media after this setting has started changing.
        async with self._inventory_refresh_lock:
            if (
                not wanted()
                or not self._preview_is_current()
                or self.get_device_by_id(device.id) is not device
            ):
                raise SessionSupersededError("The camera or Ring session changed")
            # The SDK silently skips its PATCH when the raw motion setting is absent.
            settings = device._attrs.get("settings")
            if (
                self.camera_privacy.view(device).motion_allowed is None
                or not isinstance(settings, dict)
                or type(settings.get("motion_detection_enabled")) is not bool
            ):
                raise RuntimeError("Motion detection is unknown for this camera")
            token = self.camera_privacy.begin_change(device)
            try:
                await device.async_set_motion_detection(desired)
            finally:
                self.camera_privacy.end_change(token)
            if self._preview_is_current():
                try:
                    await self._async_read_devices(self._ring)
                except Exception as exc:
                    raise CameraPrivacyReadbackError(
                        "Ring accepted the change, but privacy could not be verified."
                    ) from exc
                observed_device = self.get_device_by_id(device.id)
                if observed_device is not None and observed_device.family == device.family:
                    observed = self.camera_privacy.view(observed_device).motion_allowed
                    if observed is not None:
                        return observed
                raise CameraPrivacyReadbackError("Ring did not report the motion setting.")
            raise SessionSupersededError("The Ring session changed during the write")

    def retain_media_resources(self, resources) -> None:
        with self._media_resources_lock:
            if self._stopped:
                raise SessionSupersededError("The Ring client stopped before media admission")
            self._media_resources.add(resources)

    def release_media_resources(self, resources) -> None:
        with self._media_resources_lock:
            self._media_resources.discard(resources)

    def get_device_by_id(self, device_id: int) -> Any | None:
        """Return a Ring device by API id."""
        for device in self.all_devices:
            if getattr(device, "id", None) == device_id:
                return device
        return None

    def snapshot_for_device(
        self, device, *, cancel_event: threading.Event | None = None
    ) -> bytes | None:
        """Return snapshot bytes for a device, including cached snapshot fallback."""
        if self._ring is None:
            return None
        return self._run_preview(self._async_snapshot_bytes(device), cancel_event)

    def last_event_frame_for_device(
        self, device, *, cancel_event: threading.Event | None = None
    ) -> bytes | None:
        """Return a first-frame preview from the latest event, with snapshot fallback."""
        if self._ring is None:
            return None
        return self._run_preview(self._async_last_event_frame_for_device(device), cancel_event)

    def event_preview_for_device(
        self, device, event, *, cancel_event: threading.Event | None = None
    ) -> bytes | None:
        """Return the best preview image for a Ring push event."""
        if self._ring is None:
            return None
        event_id = getattr(event, "id", None)
        return self._run_preview(
            self._async_event_preview_for_device(device, event_id, event), cancel_event
        )

    @_bounded_preview
    async def _async_event_preview_for_device(
        self,
        device,
        event_id: int | None,
        event,
    ) -> bytes | None:
        history_event = None
        if event_id is not None:
            history_event = await self._async_find_history_event(device, event_id)
        return await self._async_event_preview_bytes(device, event_id, event, history_event)

    @_bounded_preview
    async def _async_last_event_frame_for_device(self, device) -> bytes | None:
        try:
            history = await device.async_history(limit=1)
            if not history:
                _log.debug("No history for %s; using cached snapshot", device.name)
                return await self._async_cached_snapshot_bytes(device.id)

            event_id = history[0].get("id")
            if event_id is None:
                return await self._async_cached_snapshot_bytes(device.id)

            history_snapshot = await self._async_history_snapshot_bytes(history[0])
            if history_snapshot:
                _log.debug("Fetched history snapshot preview for %s", device.name)
                return history_snapshot

            url = await device.async_recording_url(event_id)
            if not url:
                _log.debug("No recording URL for event %s; using cached snapshot", event_id)
                return await self._async_cached_snapshot_bytes(device.id)

            png_bytes = await self._preview.recording(url)
            _log.debug("Decoded first frame from recording for %s", device.name)
            return png_bytes if self._preview_is_current() else None
        except Exception as exc:
            _log.debug("Latest event preview failed for %s: %s", device.name, exc)
            return await self._async_cached_snapshot_bytes(device.id)

    def event_history(
        self,
        limit: int = 50,
        *,
        kind: str | None = None,
        older_than: int | dict[int, int] | None = None,
        device_ids: set[int] | None = None,
        enforce_limit: bool = False,
    ) -> tuple[list, list[dict[str, Any]]]:
        """Return devices and merged events for callers that do not paginate."""
        page = self.event_history_page(
            limit,
            kind=kind,
            older_than=older_than,
            device_ids=device_ids,
            enforce_limit=enforce_limit,
        )
        return page.devices, page.events

    def event_history_page(
        self,
        limit: int = 50,
        *,
        kind: str | None = None,
        older_than: int | dict[int, int] | None = None,
        device_ids: set[int] | None = None,
        enforce_limit: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> CameraHistoryPage:
        if self._ring is None:
            return CameraHistoryPage([])
        return self._run(
            self._async_event_history(
                limit,
                kind=kind,
                older_than=older_than,
                device_ids=device_ids,
                enforce_limit=enforce_limit,
                cancel_event=cancel_event,
            )
        )

    async def _async_event_history(
        self,
        limit: int,
        *,
        kind: str | None = None,
        older_than: int | dict[int, int] | None = None,
        device_ids: set[int] | None = None,
        enforce_limit: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> CameraHistoryPage:
        """Read at most one bounded raw page per camera, even for sparse filters.

        The SDK's enforce_limit doubles the request on every miss. Keep the
        legacy argument for callers but never send it or the filter to Ring.
        """
        cameras = [
            device
            for device in self.all_devices
            if getattr(device, "family", None) in CAMERA_FAMILIES
        ]
        page = CameraHistoryPage(cameras)
        if device_ids is not None:
            page.exhausted.update(device_ids - {device.id for device in cameras})
        slots = asyncio.Semaphore(_HISTORY_CONCURRENCY)
        raw_limit = max(1, min(limit, _HISTORY_RAW_LIMIT))
        wanted = normalized_event_kind(kind) if kind else None

        def cancelled():
            return self._stop_event.is_set() or (cancel_event is not None and cancel_event.is_set())

        async def read_camera(device):
            device_id = device.id
            cursor = older_than.get(device_id) if isinstance(older_than, dict) else older_than
            kwargs = {"limit": raw_limit}
            if cursor is not None:
                kwargs["older_than"] = cursor
            try:
                async with slots:
                    if cancelled():
                        return
                    async with asyncio.timeout(_HISTORY_CAMERA_TIMEOUT):
                        raw = await device.async_history(**kwargs)
                rows = raw[:raw_limit]
                oldest = min((int(event["id"]) for event in rows), default=None)
                matched = [
                    dict(event, _device=device)
                    for event in rows
                    if wanted is None or normalized_event_kind(event) == wanted
                ]
            except Exception as exc:
                page.failed.add(device_id)
                _log.debug("Camera history fetch failed (%s)", type(exc).__name__)
                return
            page.events.extend(matched)
            if oldest is None or (cursor is not None and oldest >= cursor):
                page.exhausted.add(device_id)
            else:
                page.cursors[device_id] = oldest

        # A slow camera cannot discard results from its peers. Cancel outstanding
        # calls, including semaphore waiters, on navigation or the page deadline.
        async with asyncio.TaskGroup() as group:
            requests = {
                group.create_task(read_camera(device)): device.id
                for device in cameras
                if device_ids is None or device.id in device_ids
            }
            pending = set(requests)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _HISTORY_PAGE_TIMEOUT
            while pending:
                remaining = deadline - loop.time()
                if cancelled() or remaining <= 0:
                    for task in pending:
                        task.cancel()
                        page.failed.add(requests[task])
                    break
                _, pending = await asyncio.wait(pending, timeout=min(remaining, 0.1))
        return page

    def recording_target_current(self, device, generation: int) -> bool:
        """Only the selected account can act on its recordings or local archive."""
        return (
            _is_active_client_generation(self, generation)
            and self.is_authenticated
            and not self._stopped
            and not self._stop_event.is_set()
            and (
                device is None  # A local Favorite may outlive its camera.
                or (
                    getattr(device, "family", None) in CAMERA_FAMILIES
                    and any(candidate is device for candidate in self.all_devices)
                )
            )
        )

    async def async_recording_url(self, device, event_id: int, generation: int) -> str | None:
        """Check again on the Ring loop, including after a queued submission."""
        if device is None or not self.recording_target_current(device, generation):
            return None
        url = await device.async_recording_url(event_id)
        return url if self.recording_target_current(device, generation) else None

    def recording_url(self, device, event_id: int, generation: int) -> str | None:
        """Return a playable recording URL for the original Ring session only."""
        if not self.recording_target_current(device, generation):
            return None
        return self._run(self.async_recording_url(device, event_id, generation))

    def is_event_active(self, event) -> bool:
        """Return whether a push event should still have an active live event."""
        started_at = float(getattr(event, "now", 0) or 0)
        expires_in = float(getattr(event, "expires_in", 0) or 0)
        return time.time() < started_at + expires_in

    def camera_notification_current(self, generation, lease) -> bool:
        return (
            _is_active_client_generation(self, generation)
            and self.is_authenticated
            and not self._stopped
            and (lease is None or self.camera_privacy.valid(lease))
        )

    def apply_camera_notification(self, generation, lease, callback) -> None:
        """Fence visible delivery or navigation against account and privacy retirement."""
        # Publication and logout both use this admission lock. Keep the session
        # state lock free for ordinary readers during the synchronous GTK handoff.
        with _alarm_command_lock:
            if not self.camera_notification_current(generation, lease):
                return
            if lease is None:
                callback()
            else:
                self.camera_privacy.apply(lease, callback)

    def get_event_notification_context(
        self, event, lease, *, include_image: bool, include_summary: bool
    ) -> dict[str, Any]:
        """Enrich only through the camera and grant captured on event receipt."""
        if self._ring is None or not self.camera_privacy.valid(lease):
            return {}

        async def bounded_context():
            async with asyncio.timeout(1):
                return await self._async_event_notification_context(
                    event, lease, include_image=include_image, include_summary=include_summary
                )

        return self._run(bounded_context())

    async def _async_event_notification_context(
        self, event, lease, *, include_image: bool, include_summary: bool
    ) -> dict[str, Any]:
        if not self.camera_privacy.valid(lease) or not self._preview_is_current():
            return {}
        token = _CAMERA_PREVIEW_LEASE.set((self, lease))
        try:
            device = lease.device
            event_id = getattr(event, "id", None)
            history_event = None
            if event_id is not None:
                history_event = await self._async_find_history_event(device, event_id)
            if not self._preview_is_current():
                return {}

            image = (
                await self._async_event_preview_bytes(device, event_id, event, history_event)
                if include_image
                else None
            )
            if not self._preview_is_current():
                return {}
            description = _extract_event_description(history_event) if include_summary else None
            return {"description": description, "image_bytes": image}
        finally:
            _CAMERA_PREVIEW_LEASE.reset(token)

    async def _async_find_history_event(self, device, event_id: int) -> dict[str, Any] | None:
        try:
            history = await device.async_history(limit=20)
        except Exception as exc:
            _log.debug("History lookup failed for notification event %s: %s", event_id, exc)
            return None

        for item in history:
            if int(item.get("id", -1)) == int(event_id):
                return item
        return None

    @_bounded_preview
    async def _async_event_preview_bytes(
        self,
        device,
        event_id: int | None,
        event,
        history_event: dict[str, Any] | None,
    ) -> bytes | None:
        history_snapshot = await self._async_history_snapshot_bytes(history_event)
        if history_snapshot:
            return history_snapshot

        if event_id is not None and not self.is_event_active(event):
            recording_frame = await self._async_first_recording_frame(device, event_id)
            if recording_frame:
                return recording_frame

        snapshot = await self._async_snapshot_bytes(device)
        if snapshot:
            return snapshot

        if event_id is not None:
            return await self._async_first_recording_frame(device, event_id)

        return None

    @_bounded_preview
    async def _async_history_snapshot_bytes(
        self,
        history_event: dict[str, Any] | None,
    ) -> bytes | None:
        snapshot_url = history_event.get("snapshot_url") if history_event else None
        if not snapshot_url:
            return None

        try:
            try:
                endpoint = authenticated_snapshot_url(snapshot_url)
            except Exception:
                # Signed CDN URLs receive no Ring bearer token or SDK cookies.
                image = await self._preview.image_url(snapshot_url)
            else:
                data = await _bounded_snapshot_bytes(self._ring.auth, endpoint)
                image = await self._preview.normalize_image(data)
            return image if self._preview_is_current() else None
        except Exception as exc:
            _log.debug("Notification history snapshot fetch failed: %s", exc)
        return None

    @_bounded_preview
    async def _async_snapshot_bytes(self, device) -> bytes | None:
        from halo_gtk.live_sessions import active_session_for_device

        async def stream_preview(session):
            if not self._preview_is_current():
                return None
            # An old wrapper or account can still be closing with the same API
            # ID. Suppress its camera wake, but never reuse its displayed frame.
            if session.device is device:
                frame = await asyncio.to_thread(session.get_current_frame_png)
                if frame is not None and self._preview_is_current():
                    return frame
            return await self._async_cached_snapshot_bytes(device.id, device_name=device.name)

        session = active_session_for_device(device)
        if session is not None:
            return await stream_preview(session)
        try:
            from ring_doorbell.const import SNAPSHOT_ENDPOINT, SNAPSHOT_TIMESTAMP_ENDPOINT

            # Follow the pinned SDK's timestamp/retry sequence, but fetch the
            # image through our streaming cap instead of SDK resp.read().
            async with asyncio.timeout(8):
                payload = {"doorbot_ids": [device.id]}
                await self._ring.async_query(
                    SNAPSHOT_TIMESTAMP_ENDPOINT, method="POST", json=payload
                )
                session = active_session_for_device(device)
                if session is not None:
                    return await stream_preview(session)
                requested = time.time()
                for _attempt in range(2):
                    await asyncio.sleep(1)
                    if not self._preview_is_current():
                        return None
                    session = active_session_for_device(device)
                    if session is not None:
                        return await stream_preview(session)
                    response = await self._ring.async_query(
                        SNAPSHOT_TIMESTAMP_ENDPOINT, method="POST", json=payload
                    )
                    session = active_session_for_device(device)
                    if session is not None:
                        return await stream_preview(session)
                    if response.json()["timestamps"][0]["timestamp"] / 1000 > requested:
                        if not self._preview_is_current():
                            return None
                        data = await _bounded_snapshot_bytes(
                            self._ring.auth, SNAPSHOT_ENDPOINT.format(device.id)
                        )
                        image = await self._preview.normalize_image(data)
                        return image if self._preview_is_current() else None
        except Exception as exc:
            _log.debug("Notification snapshot fetch failed for %s: %s", device.name, exc)

        return await self._async_cached_snapshot_bytes(device.id, device_name=device.name)

    @_bounded_preview
    async def _async_cached_snapshot_bytes(
        self,
        device_id: int,
        *,
        device_name: str | None = None,
    ) -> bytes | None:
        try:
            from ring_doorbell.const import SNAPSHOT_ENDPOINT

            data = await _bounded_snapshot_bytes(
                self._ring.auth, SNAPSHOT_ENDPOINT.format(device_id)
            )
            image = await self._preview.normalize_image(data)
            return CachedSnapshot(image) if image and self._preview_is_current() else None
        except Exception as exc:
            label = device_name or str(device_id)
            _log.debug("Cached snapshot fetch failed for %s: %s", label, exc)

        return None

    @_bounded_preview
    async def _async_first_recording_frame(self, device, event_id: int) -> bytes | None:
        try:
            if not self._preview_is_current():
                return None
            url = await device.async_recording_url(event_id)
            if not url:
                return None
            image = await self._preview.recording(url)
            return image if self._preview_is_current() else None
        except Exception as exc:
            _log.debug("Notification recording preview failed for event %s: %s", event_id, exc)
            return None

    def _preview_is_current(self) -> bool:
        admission = _CAMERA_PREVIEW_LEASE.get()
        if admission is not None:
            client, lease = admission
            if client is not self or not self.camera_privacy.valid(lease):
                return False
        generation = self._published_generation
        return (
            not self._stopped
            and not self._stop_event.is_set()
            and (generation is None or _is_active_client_generation(self, generation))
        )

    # ------------------------------------------------------------------
    # Background FCM listener
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start independent camera-event and Alarm services without blocking."""
        if self._ring is None:
            return
        self._stop_event.clear()
        if self._privacy_future is None or self._privacy_future.done():
            self._privacy_future = self.submit(self._async_refresh_camera_privacy())
        if self._listener_future is None or self._listener_future.done():
            self._listener_future = self.submit(self._async_listen())
            _log.debug("FCM listener task submitted")
        generation = self._published_generation
        if _is_active_client_generation(self, generation) and (
            self._alarm_future is None or self._alarm_future.done()
        ):
            self._alarm_future = self.submit(self._async_run_alarm(generation))
            _log.debug("Ring Alarm task submitted")

    def stop(self) -> None:
        """Stop the listener, close the ring auth session, shut down the loop."""
        with self._loop_lock:
            self._stopped = True
        self.recent_activity.clear()
        self.camera_privacy.invalidate()
        privacy_future = self._privacy_future
        self._privacy_future = None
        if privacy_future is not None:
            privacy_future.cancel()
        self._stop_event.set()
        self._preview.close()
        from halo_gtk.save_jobs import cancel_for_client

        cancel_for_client(self)
        with self._preview_tasks_lock:
            preview_tasks = tuple(self._preview_tasks)
        for task in preview_tasks:
            loop = task.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)
        self._retire_event_listener_revision()
        self._signal_alarm_stop()
        alarm_future = self._alarm_future
        self._alarm_future = None
        listener_future = self._listener_future
        self._listener_future = None

        self._wait_for_background_future(alarm_future, _ALARM_STOP_TIMEOUT, "Ring Alarm")
        self._wait_for_background_future(listener_future, _LISTENER_STOP_TIMEOUT, "FCM listener")

        # Hold the loop lock so a concurrent _ensure_loop() can't race the
        # teardown (read/replace self._loop/_loop_thread) and spawn an orphan loop.
        with self._loop_lock:
            loop = self._loop
            thread = self._loop_thread
            if loop and not loop.is_closed() and loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(self._async_close(), loop).result(
                        timeout=_ASYNC_CLOSE_TIMEOUT
                    )
                except Exception as exc:
                    _log.debug("Error during async close: %s", exc)
                loop.call_soon_threadsafe(loop.stop)

            if thread is not None and thread.is_alive():
                thread.join(timeout=_LOOP_JOIN_TIMEOUT)
                if thread.is_alive():
                    _log.warning("Ring asyncio thread did not stop within timeout")
                    return

            self._loop = None
            self._loop_thread = None

    def _signal_alarm_stop(self) -> None:
        stop_event = self._alarm_stop_event
        loop = self._loop
        if stop_event is None or loop is None or loop.is_closed() or not loop.is_running():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(stop_event.set)

    @staticmethod
    def _wait_for_background_future(
        future: concurrent.futures.Future | None,
        timeout: float,
        label: str,
    ) -> None:
        if future is None:
            return
        if future.done():
            try:
                future.result()
            except concurrent.futures.CancelledError:
                pass
            except Exception as exc:
                _log.debug("%s stopped with error (%s)", label, type(exc).__name__)
            return
        try:
            future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            with contextlib.suppress(Exception):
                future.result(timeout=1)
        except Exception as exc:
            _log.debug("%s stopped with error (%s)", label, type(exc).__name__)

    async def _async_close(self) -> None:
        """Close feature requests, shared transport, then Auth-owned HTTP."""
        with self._media_resources_lock:
            media = tuple(self._media_resources)
            self._media_resources.clear()
        # stop() refuses new submissions before invalidating privacy. Retained
        # media must still close on this existing loop before Auth disappears.
        if media:
            await asyncio.gather(
                *(resource.close_for_client() for resource in media), return_exceptions=True
            )
        ancillary = self._ancillary_task
        self._ancillary_task = None
        if ancillary is not None:
            ancillary.cancel()
            await asyncio.gather(ancillary, return_exceptions=True)
        discovery = self._alarm_discovery_task
        self._alarm_discovery_task = None
        if discovery is not None and not discovery.done():
            discovery.cancel()
            await asyncio.gather(discovery, return_exceptions=True)
        service = self._alarm_service
        self._alarm_service = None
        self._alarm_stop_event = None
        if service is None:
            service = self._alarm_closing_service
        if service is not None:
            try:
                await self._async_close_alarm_service(service)
            except Exception as exc:
                _log.debug("Ring Alarm close failed (%s)", type(exc).__name__)
        history = self._alarm_history_service
        if history is not None:
            await history.close()
        gateway = self._alarm_gateway
        if gateway is not None:
            await gateway.close()
        self._alarm_history_service = None
        self._alarm_gateway = None
        await self._intercoms.close()
        await self._light_groups.close()
        await self._lighting_actions.close()
        await self._chimes.close()
        transport = self._ring_json_transport
        self._ring_json_transport = None
        if transport is not None:
            await transport.close()
        ring = self._ring
        self._authenticated = False
        self._ring = None
        self._pending_auth_token = None
        if ring is not None:
            await self._close_auth(ring.auth)

    async def _async_listen(self) -> None:
        from ring_doorbell import RingEventListener, RingEventListenerConfig

        from halo_gtk.fcm_compat import install_fcm_header_compatibility

        install_fcm_header_compatibility()
        # Let the SDK retry briefly within one connection. Halo owns longer
        # outages so backoff never grows inside an invisible SDK retry loop.
        config = RingEventListenerConfig.default_config()

        await asyncio.wrap_future(_credential_worker.submit(self._load_owned_event_credentials))
        backoff = _LISTENER_RECONNECT_MIN
        while not self._stop_event.is_set():
            generation, listener_revision, credentials = self._event_listener_context()
            listener = RingEventListener(
                self._ring,
                credentials=credentials,
                credentials_updated_callback=partial(
                    self._on_event_credentials_updated,
                    generation=generation,
                    listener_revision=listener_revision,
                ),
                config=config,
            )
            listener.add_notification_callback(
                partial(self._on_listener_event, generation, listener_revision)
            )
            self._set_owned_listener_state(LISTENER_CONNECTING)
            connected = False
            try:
                async with asyncio.timeout(_LISTENER_START_TIMEOUT):
                    started = await listener.start()
                if started:
                    _log.debug("Ring subscribed; waiting for the push receiver")
                    connected = await self._monitor_push_listener(listener)
            except Exception as exc:
                _log.warning("Ring push listener attempt failed (%s)", type(exc).__name__)
            finally:
                self._retire_event_listener_revision(listener_revision)
                self._set_owned_listener_state(LISTENER_OFFLINE)
                await self._stop_push_listener(listener)
                _log.info("FCM event listener stopped")

            if not self._stop_event.is_set():
                if connected:
                    backoff = _LISTENER_RECONNECT_MIN
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2, _LISTENER_RECONNECT_MAX)

    @staticmethod
    async def _stop_push_listener(listener) -> None:
        # The pinned SDK cancels its tasks in stop() without awaiting them.
        # Drain the old receiver before moving on to a replacement.
        receiver = getattr(listener, "_receiver", None)
        tasks = list(getattr(receiver, "tasks", ()))
        refresh = getattr(listener, "session_refresh_task", None)
        if refresh is not None:
            tasks.append(refresh)
        try:
            async with asyncio.timeout(_LISTENER_STOP_TIMEOUT):
                await listener.stop()
        except Exception as exc:
            _log.debug("FCM listener shutdown failed (%s)", type(exc).__name__)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                done, _ = await asyncio.wait(tasks, timeout=_LISTENER_STOP_TIMEOUT)
                for task in done:
                    if not task.cancelled():
                        task.exception()

    def _on_listener_event(self, generation, revision, event) -> None:
        if self._event_listener_revision == revision and _is_active_client_generation(
            self, generation
        ):
            self._on_ring_event(event)

    async def _monitor_push_listener(self, listener) -> bool:
        # The pinned SDK starts a one-shot renewal. Take ownership before it
        # issues a competing check-in; keep the existing receiver and callbacks.
        sdk_refresh = listener.session_refresh_task
        if sdk_refresh is not None:
            sdk_refresh.cancel()
            await asyncio.gather(sdk_refresh, return_exceptions=True)
            listener.session_refresh_task = None

        now = privacy_time()
        renew_at = now + listener.SESSION_REFRESH_INTERVAL
        retry = _LISTENER_RECONNECT_MIN
        connect_deadline = now + _LISTENER_CONNECT_TIMEOUT
        connected_once = False
        previous_phase = None
        while not self._stop_event.is_set():
            now = privacy_time()
            receiver = getattr(listener, "_receiver", None)
            phase = getattr(getattr(receiver, "run_state", None), "name", None)
            if phase != previous_phase:
                _log.debug("FCM receiver phase: %s", phase)
                previous_phase = phase
            state = self._derive_listener_state(listener)
            if state == LISTENER_OFFLINE:
                _log.debug("FCM receiver stopped before listener shutdown")
                break
            if phase == "STARTED":
                if not connected_once:
                    _log.info("FCM event listener connected")
                    connected_once = True
                connect_deadline = now + _LISTENER_CONNECT_TIMEOUT
            elif now >= connect_deadline:
                _log.warning("FCM receiver did not connect before its deadline (%s)", phase)
                break
            self._set_owned_listener_state(state)
            if now >= renew_at or (
                listener.subscribed is not True and retry == _LISTENER_RECONNECT_MIN
            ):
                self._set_owned_listener_state(LISTENER_DEGRADED)
                listener.subscribed = False
                try:
                    async with asyncio.timeout(30):
                        await self._ring.async_create_session()
                        await listener.add_subscription_to_ring(listener.fcm_token)
                except Exception as exc:
                    _log.warning("Ring push subscription renewal failed (%s)", type(exc).__name__)
                    listener.subscribed = False
                if listener.subscribed is True:
                    renew_at = privacy_time() + listener.SESSION_REFRESH_INTERVAL
                    retry = _LISTENER_RECONNECT_MIN
                else:
                    renew_at = privacy_time() + retry
                    retry = min(retry * 2, _LISTENER_RECONNECT_MAX)
                self._set_owned_listener_state(self._derive_listener_state(listener))
            await self._sleep_or_stop(_LISTENER_MONITOR_INTERVAL)
        return connected_once

    def _load_owned_event_credentials(self) -> None:
        generation = self._published_generation
        with _session_lock:
            if self._event_credentials_loaded or not _is_active_client_generation(self, generation):
                return
        try:
            credentials = load_ring_event_credentials()
        except Exception:
            credentials = None
            _log.warning("Stored FCM credentials could not be loaded; registering again")
        with _session_lock:
            if not self._event_credentials_loaded and _is_active_client_generation(
                self, generation
            ):
                self._event_credentials = credentials
                self._event_credentials_loaded = True

    def _event_listener_context(
        self,
    ) -> tuple[int | None, int, dict[str, Any] | None]:
        with _session_lock:
            self._event_listener_revision += 1
            credentials = (
                validate_ring_event_credentials(self._event_credentials)
                if self._event_credentials is not None
                else None
            )
            return self._published_generation, self._event_listener_revision, credentials

    def _retire_event_listener_revision(self, revision: int | None = None) -> None:
        with _session_lock:
            if revision is None or self._event_listener_revision == revision:
                self._event_listener_revision += 1

    def _discard_event_credentials(self) -> None:
        with _session_lock:
            self._event_credentials = None
            self._event_credentials_loaded = True
            self._event_listener_revision += 1

    def _on_event_credentials_updated(
        self,
        credentials: Any,
        *,
        generation: int | None,
        listener_revision: int,
    ) -> concurrent.futures.Future | None:
        try:
            validated = validate_ring_event_credentials(credentials)
        except Exception:
            _log.warning("FCM listener supplied invalid credentials; update ignored")
            return

        with _session_lock:
            if (
                not _is_active_client_generation(self, generation)
                or self._event_listener_revision != listener_revision
            ):
                return
            # Keep the valid update for the next reconnect even when the desktop
            # secret service is temporarily unavailable.
            self._event_credentials = validated
            self._event_credentials_loaded = True
            return _credential_worker.submit(self._persist_event_credentials, generation, validated)

    def _persist_event_credentials(self, generation, credentials) -> None:
        with _session_lock:
            if (
                not _is_active_client_generation(self, generation)
                or self._event_credentials is not credentials
            ):
                return
        try:
            save_ring_event_credentials(credentials)
        except Exception:
            _log.warning(
                "Updated FCM credentials could not be saved; retaining them for this session"
            )

    def _set_owned_listener_state(self, state: str) -> None:
        _set_listener_state(
            state,
            expected_client=self,
            generation=self._published_generation,
        )

    async def _sleep_or_stop(self, seconds: float) -> None:
        elapsed = 0.0
        while elapsed < seconds and not self._stop_event.is_set():
            await asyncio.sleep(0.5)
            elapsed += 0.5

    @staticmethod
    def _derive_listener_state(listener) -> str:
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

    def _on_alarm_snapshot(self, snapshot: AlarmAccountSnapshot) -> None:
        """Receive an Alarm snapshot on the asyncio thread and marshal it to GTK."""
        from gi.repository import GLib

        from halo_gtk import config
        from halo_gtk.notifications import alarm_event_enabled

        generation = self._published_generation
        if snapshot.generation != generation or not _is_active_client_generation(self, generation):
            return
        cfg = config.load()
        with self._alarm_snapshot_lock:
            if self._alarm_generation not in (None, generation):
                return
            self._alarm_generation = generation
            previous_ids = {location.location_id for location in self._alarm_snapshot.locations}
            self._alarm_snapshot = snapshot
            for event in self._alarm_event_reducer.update(snapshot):
                if alarm_event_enabled(event, cfg):
                    self._alarm_event_buffer.put(event)
            removed = previous_ids - {location.location_id for location in snapshot.locations}
            if snapshot.error_code == "discovery-unavailable" or snapshot.status in {
                AlarmServiceStatus.ONLINE,
                AlarmServiceStatus.DEGRADED,
                AlarmServiceStatus.NO_SYSTEM,
            }:
                # Revoke memory authority immediately, even when every disk worker
                # is busy. Regrant needs a fresh cloud receipt and a new serial.
                present = {location.location_id for location in snapshot.locations}
                self._history_access_receipts = {
                    identity: received
                    for identity, received in self._history_access_receipts.items()
                    if identity in present
                }
                self._history_result_revisions = {
                    identity: revision
                    for identity, revision in self._history_result_revisions.items()
                    if identity in present
                }
                for location_id in removed:
                    self._alarm_event_buffer.revoke(location_id)
                    if not self._alarm_withdraw_all:
                        self._alarm_pending_revocations.add(location_id)
                        if len(self._alarm_pending_revocations) > MAX_PENDING_EVENTS:
                            self._alarm_pending_revocations.clear()
                            self._alarm_withdraw_all = True
                    if self._alarm_history_service is not None:
                        self._alarm_history_service.revoke_location(location_id)
            schedule = not self._alarm_dispatch_pending
            self._alarm_dispatch_pending = True
        self._queue_history_reconciliation(snapshot, generation)
        if schedule:
            GLib.idle_add(self._dispatch_alarm_snapshot, snapshot, generation)

    def _dispatch_alarm_snapshot(
        self,
        snapshot: AlarmAccountSnapshot,
        generation: int,
    ) -> bool:
        if snapshot.generation != generation or not _is_active_client_generation(self, generation):
            return False
        with self._alarm_snapshot_lock:
            if self._alarm_generation not in (None, generation):
                return False
            if self._alarm_dispatch_pending:
                snapshot = self._alarm_snapshot
                self._alarm_dispatch_pending = False
            events, suppressed = self._alarm_event_buffer.drain()
            self._alarm_notification_gap_count += suppressed
            revoked = tuple(self._alarm_pending_revocations)
            withdraw_all = self._alarm_withdraw_all
            self._alarm_pending_revocations.clear()
            self._alarm_withdraw_all = False
        from halo_gtk.notifications import send_alarm_notification, withdraw_alarm_notifications

        # Revoke old displays before showing current events, including a
        # location removed then regranted during the same GTK dispatch gap.
        if withdraw_all:
            withdraw_alarm_notifications(generation=generation)
        else:
            for location_id in revoked:
                withdraw_alarm_notifications(generation=generation, location_id=location_id)
        for event in events:
            if not _is_active_client_generation(self, generation):
                return False
            with self._alarm_snapshot_lock:
                allowed = (
                    self._alarm_generation == generation
                    and self._alarm_snapshot.generation == generation
                    and self._alarm_snapshot.find_location(event.location_id) is not None
                )
            if allowed:
                # Preserve a transient critical observation even if its
                # signal cleared, while discarding revoked location data.
                send_alarm_notification(event)
        if suppressed:
            _log.warning("Alarm notification updates coalesced or dropped (%d)", suppressed)
        for callback in list(self._alarm_callbacks):
            if not _is_active_client_generation(self, generation):
                return False
            with self._alarm_snapshot_lock:
                if self._alarm_generation not in (None, generation):
                    return False
                if self._alarm_generation is not None:
                    snapshot = self._alarm_snapshot
            try:
                callback(snapshot)
            except Exception as exc:
                _log.debug("Alarm snapshot callback error (%s)", type(exc).__name__)
        return False

    def add_event_callback(self, callback) -> None:
        """Register a callable to be invoked (on the GTK main thread) for every FCM event."""
        if callback not in self._event_callbacks:
            self._event_callbacks.append(callback)

    def remove_event_callback(self, callback) -> None:
        """Remove a previously registered FCM event callback."""
        with contextlib.suppress(ValueError):
            self._event_callbacks.remove(callback)

    def _on_ring_event(self, event) -> None:
        """Called from the asyncio thread; marshal to GTK main loop."""
        from gi.repository import GLib

        generation = self._published_generation
        if not _is_active_client_generation(self, generation):
            return
        kind = event_field(event, "device_kind")
        if isinstance(kind, str) and kind.startswith("intercom_"):
            # No worker/media enrichment and no automatic write for access events.
            self._intercoms.queue_event(event)
            return
        from halo_gtk.notifications import camera_notification_target

        event = camera_event(event)
        target = camera_notification_target(event, self, generation)
        # Some receivers send an update before the original. Keep whichever
        # arrives first. Missing IDs must not collapse unrelated alerts.
        if target.device_id is not None and target.event_id is not None:
            recent = self._recent_camera_events
            now = privacy_time()
            while recent and next(iter(recent.values())) <= now:
                recent.popitem(last=False)
            key = (generation, target.device_id, target.event_id, target.kind)
            if key in recent:
                return
            recent[key] = now + 300
            if len(recent) > 512:
                recent.popitem(last=False)
        GLib.idle_add(self._dispatch_event, event, target)

    def _dispatch_intercom_event(self, device, generation):
        if not _is_active_client_generation(self, generation):
            return False
        current = self.get_intercom_snapshot().find_device(device.api_id)
        if current is None or current.identity_epoch != device.identity_epoch:
            return False
        from halo_gtk.intercom_notifications import send_intercom_notification

        send_intercom_notification(current, device.observations[0], generation)
        return False

    def _dispatch_event(self, event, target) -> bool:
        with _session_lock:
            if self._stopped or not _is_active_client_generation(self, target.generation):
                return False
            self.recent_activity.record(event)
        from halo_gtk.notifications import send_ring_notification

        send_ring_notification(event, target)
        for cb in list(self._event_callbacks):
            try:
                cb(event)
            except Exception as exc:
                _log.debug("Event callback error: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Token persistence (module-level so they can be passed as plain callbacks)
# ---------------------------------------------------------------------------


def _restorable_token() -> dict | None:
    if account_recovery.cleanup_pending():
        return None
    account_recovery.load_connection_time()
    return _load_token()


def _load_token() -> dict | None:
    return load_ring_token()


def _save_token(token: dict) -> None:
    save_ring_token(token)


def save_account_email(
    email: str,
    *,
    expected_client: RingClient | None = None,
) -> None:
    _credential_worker.submit(_save_account_email, email, expected_client).result()


def _save_account_email(email, expected_client) -> None:
    global _account_email_cache, _account_email_loaded
    with _session_lock:
        owner = _client
        if expected_client is not None and owner is not expected_client:
            raise SessionSupersededError("Ring session was superseded before sign-in completed")
        previous_email = _account_email_cache
        loaded = _account_email_loaded
        generation = _active_client_generation
    if not loaded:
        previous_email = load_ring_account_email()
    account_changed = bool(previous_email) and (
        previous_email.strip().casefold() != email.strip().casefold()
    )
    with _session_lock:
        if owner is not _client or generation != _active_client_generation:
            raise SessionSupersededError("Ring session was superseded before sign-in completed")
        if account_changed:
            discard = getattr(owner, "_discard_event_credentials", None)
            if callable(discard):
                discard()
    if account_changed:
        clear_ring_event_credentials()
    save_ring_account_email(email)
    with _session_lock:
        if _client is owner and generation == _active_client_generation:
            _account_email_cache = email
            _account_email_loaded = True


def _clear_token() -> None:
    clear_ring_token()


def is_ring_session_rejected(exc: Exception) -> bool:
    """Return whether Ring rejected API session creation after OAuth succeeded."""
    message = str(exc)
    return (
        "status code 406" in message
        and "/clients_api/session" in message
        and "Not Acceptable" in message
    )


def is_ring_grant_rejected(exc: Exception) -> bool:
    """Only an explicit invalid_grant response invalidates the saved refresh token."""
    from oauthlib.oauth2 import InvalidGrantError
    from ring_doorbell import AuthenticationError

    return isinstance(exc, AuthenticationError) and isinstance(exc.__cause__, InvalidGrantError)


def _extract_event_description(event: dict[str, Any] | None) -> str | None:
    if not event:
        return None

    candidate_keys = (
        "full_description",
        "short_description",
        "detection_details",
        "video_description",
        "video_descriptions",
        "smart_description",
        "ai_description",
        "event_description",
        "description",
        "summary",
    )

    def _walk(value: Any) -> str | None:
        if isinstance(value, dict):
            for key in candidate_keys:
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
                if isinstance(candidate, dict | list):
                    found = _walk(candidate)
                    if found:
                        return found
            for nested in value.values():
                found = _walk(nested)
                if found:
                    return found
        elif isinstance(value, list):
            for item in value:
                found = _walk(item)
                if found:
                    return found
        return None

    return _walk(event)
