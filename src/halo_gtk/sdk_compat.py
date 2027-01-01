"""Locked SDK boundaries and process-wide adapter health.

Only fixed labels and the latest installation result cross the diagnostics
boundary. Do not retain adapter arguments, exceptions or any client instance.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import logging
import threading
from contextvars import ContextVar
from enum import StrEnum
from functools import wraps
from importlib import metadata

_log = logging.getLogger(__name__)

VALIDATED = {
    "ring-doorbell": "0.9.14",
    "firebase-messaging": "0.4.5",
    "aiortc": "1.15.0",
    "av": "17.1.0",
}


class Adapter(StrEnum):
    AUTH = "Ring token rotation"
    INVENTORY = "Ring inventory"
    PUSH = "Push headers"
    PUSH_EVENTS = "Push event parsing"
    CLOSE = "Ring WebRTC cleanup"
    ASSEMBLY = "H.264 receiver"
    CODECS = "H.264 codecs"


_health: dict[Adapter, str] = {}
_lock = threading.Lock()


def adapter_health() -> dict[str, str]:
    """Report the last attempt, without importing or installing any SDK."""
    with _lock:
        return {item.value: _health.get(item, "not attempted") for item in Adapter}


def checked_adapter(adapter: Adapter, *packages: str):
    """Gate each synchronous installer before touching any SDK method."""

    def decorate(install):
        @wraps(install)
        def checked(*args, **kwargs):
            state = "failed"
            try:
                if any(metadata.version(name) != VALIDATED[name] for name in packages):
                    state = "unsupported version"
                else:
                    state = "loaded" if install(*args, **kwargs) else "contract mismatch"
            except (ImportError, metadata.PackageNotFoundError):
                state = "unavailable"
            finally:
                with _lock:
                    _health[adapter] = state
                if state != "loaded":
                    _log.warning("%s adapter: %s", adapter.value, state)
            return state == "loaded"

        return checked

    return decorate


def async_call_supported(method, *args) -> bool:
    if not inspect.iscoroutinefunction(method):
        return False
    try:
        inspect.signature(method).bind(*args)
    except (ValueError, TypeError):
        return False
    return True


ALARM_HUB_FAMILIES = frozenset({"base_stations", "beams_bridges"})

# ring-doorbell invokes its token updater synchronously. During refresh the
# callback only queues the write. The enclosing coroutine waits for durability.
REFRESH_WRITES: ContextVar[list[concurrent.futures.Future] | None] = ContextVar(
    "refresh_writes", default=None
)


def _report_detached_save(future) -> None:
    if not future.cancelled() and (error := future.exception()) is not None:
        _log.warning("A cancelled refresh could not save the token (%s)", type(error).__name__)


@checked_adapter(Adapter.AUTH, "ring-doorbell")
def install_serialized_auth_refresh(auth) -> bool:
    """Serialize token rotation and deduplicate stale in-flight request refreshes."""
    if getattr(auth, "_halo_refresh_serialized", False):
        return True

    original_refresh = getattr(auth, "async_refresh_tokens", None)
    original_query = getattr(auth, "async_query", None)
    if not async_call_supported(original_refresh) or not async_call_supported(
        original_query, "url"
    ):
        return False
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

    renewals = set()

    async def serialized_refresh():
        # A timeout on an individual camera read must not interrupt rotation.
        task = asyncio.create_task(renew(completed_refreshes, request_refresh_generation.get()))
        renewals.add(task)
        task.add_done_callback(renewals.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_report_detached_save)
            raise

    async def renew(observed_refreshes, request_generation):
        nonlocal completed_refreshes, last_result
        async with refresh_lock:
            if request_generation is not None and completed_refreshes != request_generation:
                return last_result
            if completed_refreshes != observed_refreshes:
                return last_result
            writes = []
            scope = REFRESH_WRITES.set(writes)
            try:
                async with asyncio.timeout(30):
                    result = await original_refresh()
            except Exception as exc:
                if notify := getattr(auth, "_halo_refresh_failed", None):
                    notify(exc)
                raise
            finally:
                REFRESH_WRITES.reset(scope)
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
            auth._halo_refresh_generation = completed_refreshes
            return last_result

    async def generation_tracked_query(*args, **kwargs):
        with request_scope():
            return await original_query(*args, **kwargs)

    auth.async_refresh_tokens = serialized_refresh
    auth._halo_auth_request_scope = request_scope
    auth.async_query = generation_tracked_query
    auth._halo_refresh_serialized = True
    return True


@checked_adapter(Adapter.INVENTORY, "ring-doorbell")
def install_device_inventory_refresh(ring) -> bool:
    """Reconcile the pinned SDK collection before each group discovery."""
    if getattr(ring, "_halo_inventory_refresh_installed", False):
        return True
    update_devices = getattr(ring, "async_update_devices", None)
    if (
        not async_call_supported(update_devices)
        or not async_call_supported(getattr(ring, "async_query", None), "url")
        or not hasattr(ring, "_devices")
        or not isinstance(getattr(ring, "devices_data", None), dict)
    ):
        return False

    async def refresh_devices():
        from ring_doorbell.const import DEVICES_ENDPOINT as SDK_DEVICES_ENDPOINT

        # Keep the original hub rows. SDK indexing by ID loses malformed
        # collections and can silently collapse two rows with the same ID.
        response = await ring.async_query(SDK_DEVICES_ENDPOINT)
        raw = response.json()
        ring._halo_alarm_hubs = {
            family: raw[family] for family in ALARM_HUB_FAMILIES if family in raw
        }
        from halo_gtk.inventory import reconcile_inventory

        reconcile_inventory(ring, raw)

    ring.async_update_devices = refresh_devices
    ring._halo_inventory_refresh_installed = True
    return True
