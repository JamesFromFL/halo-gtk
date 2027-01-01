"""Shared capability, state, and submission helpers for Ring device commands."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import weakref
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import gi

gi.require_version("GLib", "2.0")

from gi.repository import GLib  # noqa: E402

from halo_gtk.camera_privacy import CAMERA_FAMILIES, privacy_time  # noqa: E402
from halo_gtk.ring_json import RingJsonError  # noqa: E402

_COMMAND_STATE_RECONCILE_SECONDS = 30.0


def has_capability(device, capability: str) -> bool:
    """Return a Ring capability without allowing SDK errors into the UI."""
    checker = getattr(device, "has_capability", None)
    if not callable(checker):
        return False
    try:
        return bool(checker(capability))
    except Exception:
        return False


def reported_light_enabled(device) -> bool:
    """Parse the light state formats exposed by supported Ring devices."""
    return _first_reported_state(device, ("light", "lights"))


def reported_siren_active(device) -> bool:
    """Parse the siren state formats exposed by supported Ring devices."""
    return _first_reported_state(device, ("siren",), include_active=True)


def _siren_sample(client, device):
    # The SDK's seconds_remaining changes only when inventory is replaced.
    # Include the receipt time to distinguish successive reports of the same value.
    try:
        return getattr(client, "_last_device_update_at", None), device.siren
    except Exception:
        return None


def refresh_siren_control(view, client, device):
    button = getattr(view, "_siren_btn", None)
    if button is None:
        return
    active = command_state.siren_active(client, device)
    button.set_tooltip_text("Stop siren" if active else "Activate siren…")
    if (icon := getattr(view, "_siren_icon", None)) is not None:
        icon.set_from_icon_name("media-playback-stop-symbolic" if active else "alarm-symbolic")
    if (label := getattr(view, "_siren_label", None)) is not None:
        label.set_label("Stop siren" if active else "Siren…")


def command_failure_summary(name, error):
    if getattr(error, "status", None) in (401, 403):
        return f"Ring rejected the command for {name}. Check your sign-in and permissions."
    if getattr(error, "possibly_sent", False):
        return (
            f"The result for {name} is unknown. The request may have reached Ring. "
            "Check the device or refresh its status before making another request."
        )
    if getattr(error, "code", None) == "lighting-busy":
        return "Another lighting request is still running. This request was not sent."
    return f"Could not complete the command for {name}."


def _first_reported_state(
    device,
    attributes: tuple[str, ...],
    *,
    include_active: bool = False,
) -> bool:
    active_strings = {"1", "on", "true"}
    if include_active:
        active_strings.add("active")
    for attribute in attributes:
        try:
            value = getattr(device, attribute)
        except Exception:
            continue
        if isinstance(value, bool):
            return value
        if isinstance(value, int | float):
            return value > 0
        if isinstance(value, str):
            return value.strip().lower() in active_strings
    return False


@dataclass
class _OptimisticState:
    light_enabled: bool | None = None
    light_expires_at: float | None = None
    siren_active_until: float | None = None
    siren_command_at: float | None = None
    siren_sample: tuple | None = None
    pending_siren: asyncio.Task | None = None
    pending_activation: bool = False
    # Retain identity-only devices so a recycled object id cannot inherit state.
    identity_device: Any | None = None


@dataclass
class _ClientState:
    reference: Callable[[], Any | None]
    devices: dict[tuple[Any, ...], _OptimisticState]


class DeviceCommandState:
    """Track successful commands that ring-doorbell does not reflect locally.

    State is scoped to the exact Ring client and a stable device identifier. This
    prevents a completed command from an old authenticated session being applied
    to a replacement client that happens to expose the same device id.
    """

    def __init__(self, *, clock: Callable[[], float] = privacy_time) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._clients: dict[int, _ClientState] = {}

    def light_enabled(self, client, device) -> bool:
        with self._lock:
            state = self._state_for(client, device, create=False)
            if state is not None and state.light_enabled is not None:
                reported = reported_light_enabled(device)
                if reported == state.light_enabled:
                    state.light_enabled = None
                    state.light_expires_at = None
                    return reported
                if state.light_expires_at is not None and state.light_expires_at > self._clock():
                    return state.light_enabled
                state.light_enabled = None
                state.light_expires_at = None
            return reported_light_enabled(device)

    def siren_active(self, client, device, *, include_pending=True) -> bool:
        with self._lock:
            state = self._state_for(client, device, create=False)
            if include_pending and state is not None and state.pending_activation:
                return True
            if state is not None and state.siren_active_until is not None:
                now = self._clock()
                started = getattr(client, "_last_device_read_started_at", None)
                if (
                    started <= state.siren_command_at
                    if started is not None
                    else state.siren_sample == _siren_sample(client, device)
                ):
                    return state.siren_active_until > now
                state.siren_active_until = None
                state.siren_command_at = None
            return self._reported_siren_active(client, device)

    def _reported_siren_active(self, client, device):
        sample = _siren_sample(client, device)
        if sample is None:
            return False
        received, remaining = sample
        if type(received) in (float, int) and type(remaining) in (float, int):
            return remaining > 0 and self._clock() - received < remaining
        return reported_siren_active(device)

    def record_light_success(self, client, device, enabled: bool) -> None:
        with self._lock:
            state = self._state_for(client, device, create=True)
            if state is not None:
                state.light_enabled = bool(enabled)
                state.light_expires_at = self._clock() + _COMMAND_STATE_RECONCILE_SECONDS

    def invalidate_light(self, client, device) -> None:
        """Retire only a camera's optimistic light value, preserving siren state."""
        with self._lock:
            state = self._state_for(client, device, create=False)
            if state is not None:
                state.light_enabled = None
                state.light_expires_at = None

    def record_siren_success(self, client, device, duration: int) -> None:
        with self._lock:
            state = self._state_for(client, device, create=True)
            if state is not None:
                now = self._clock()
                state.siren_active_until = now + max(0, duration)
                state.siren_command_at = now
                state.siren_sample = _siren_sample(client, device)

    async def camera_siren(self, client, device, duration, generation):
        """Submit one guarded camera siren request from either view.

        Stop may supersede an activation waiting for HTTP admission. Once an
        activation was sent, the shared write lane orders Stop after it.
        """
        from halo_gtk.ring_client import _is_active_client_generation

        identifier = getattr(device, "device_api_id", None)
        if (
            type(duration) is not int
            or duration not in (0, 30)
            or type(identifier) is not int
            or not 0 < identifier < 10**19
        ):
            raise RingJsonError("invalid-siren-request")

        task = asyncio.current_task()

        def check_camera():
            if (
                not _is_active_client_generation(client, generation)
                or not client.is_authenticated
                or client._stopped
                or client._stop_event.is_set()
                or device.device_api_id != identifier
                or device.family not in CAMERA_FAMILIES
                or not any(candidate is device for candidate in client.all_devices)
                or not has_capability(device, "siren")
            ):
                raise RingJsonError("camera-unavailable")

        check_camera()
        with self._lock:
            state = self._state_for(client, device, create=True)
            if state.pending_siren and (duration or not state.pending_activation):
                raise RingJsonError("siren-busy")
            if duration and self.siren_active(client, device):
                raise RingJsonError("siren-already-active")
            state.pending_siren = task
            state.pending_activation = bool(duration)

        def admission():
            check_camera()
            with self._lock:
                if state.pending_siren is not task:
                    raise RingJsonError("siren-superseded")
                if duration and self.siren_active(client, device, include_pending=False):
                    raise RingJsonError("siren-already-active")

        path = "on?duration=30" if duration else "off"
        url = f"https://api.ring.com/clients_api/doorbots/{identifier}/siren_{path}"
        try:
            receipt = await client._get_ring_json_transport().request_write(
                url, method="PUT", json=None, admission=admission
            )
            if not receipt.accepted:
                raise RingJsonError("siren-not-accepted")
            with self._lock:
                if state.pending_siren is task:
                    self.record_siren_success(client, device, duration)
        except RingJsonError as exc:
            # A lost activation response must still offer immediate Stop.
            with self._lock:
                if (
                    duration
                    and exc.possibly_sent
                    and exc.status not in (401, 403)
                    and state.pending_siren is task
                ):
                    self.record_siren_success(client, device, duration)
            raise
        finally:
            with self._lock:
                if state.pending_siren is task:
                    state.pending_siren = None
                    state.pending_activation = False

    def _state_for(self, client, device, *, create: bool) -> _OptimisticState | None:
        if client is None:
            return None
        with self._lock:
            client_state = self._client_state(client, create=create)
            if client_state is None:
                return None
            device_key, identity_device = _device_key(device)
            state = client_state.devices.get(device_key)
            if state is not None:
                if identity_device is None or state.identity_device is device:
                    return state
                # Defensive only: the retained identity normally prevents reuse.
                client_state.devices.pop(device_key, None)
            if not create:
                return None
            state = _OptimisticState(identity_device=identity_device)
            client_state.devices[device_key] = state
            return state

    def _client_state(self, client, *, create: bool) -> _ClientState | None:
        client_identity = id(client)
        state = self._clients.get(client_identity)
        if state is not None and state.reference() is client:
            return state
        if state is not None:
            self._clients.pop(client_identity, None)
        if not create:
            return None

        try:
            reference = weakref.ref(
                client,
                lambda ref, key=client_identity: self._discard_client(key, ref),
            )
        except TypeError:
            # RingClient is weak-referenceable. This fallback keeps the helper
            # correct for small proxy/fake clients that are not.
            def strong_reference(client=client):
                return client

            reference = strong_reference
        state = _ClientState(reference=reference, devices={})
        self._clients[client_identity] = state
        return state

    def _discard_client(self, client_identity: int, reference: weakref.ReferenceType) -> None:
        with self._lock:
            state = self._clients.get(client_identity)
            if state is not None and state.reference is reference:
                self._clients.pop(client_identity, None)


def _device_key(device) -> tuple[tuple[Any, ...], Any | None]:
    scope = []
    for attribute in ("family", "location_id", "kind"):
        try:
            value = getattr(device, attribute, None)
        except Exception:
            value = None
        scope.append(value if isinstance(value, str) else None)
    for attribute in ("id", "device_api_id"):
        try:
            value = getattr(device, attribute)
            hash(value)
        except Exception:
            continue
        if value is not None:
            return (*scope, attribute, type(value), value), None
    return ("identity", id(device)), device


command_state = DeviceCommandState()


def submit_observed(
    client,
    coroutine: Coroutine[Any, Any, Any],
    on_complete: Callable[[Exception | None], Any],
) -> concurrent.futures.Future | None:
    """Submit a device command and report its result on the GTK main thread."""
    try:
        future = client.submit(coroutine)
    except Exception as exc:
        coroutine.close()
        GLib.idle_add(on_complete, exc)
        return None

    def observe(done: concurrent.futures.Future) -> None:
        try:
            done.result()
        except Exception as exc:
            error = exc
        else:
            error = None
        GLib.idle_add(on_complete, error)

    future.add_done_callback(observe)
    return future
