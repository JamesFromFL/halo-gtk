"""Per-camera configurable Ring settings."""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, GLib, Gtk  # noqa: E402
from ring_doorbell.exceptions import RingTimeout  # noqa: E402

from halo_gtk import camera_privacy, device_names  # noqa: E402
from halo_gtk.camera_info import CameraInfoContent  # noqa: E402
from halo_gtk.ring_client import get_client  # noqa: E402

_log = logging.getLogger(__name__)

_CHIME_TYPES = ("Mechanical", "Digital", "Not Present")
_SETTING_TIMEOUT = 20.0
_setting_queues_lock = threading.Lock()
_setting_queues: dict[tuple, _SettingQueue] = {}


class _SettingUnavailable(RuntimeError):
    """The current camera no longer supports a queued change."""


class _DoorbellReadbackError(RuntimeError):
    """The setter returned, but no usable inventory observation followed."""


@dataclass
class _SettingRequest:
    key: str | None
    invoke: Callable[[], Any]
    current: Callable[[], bool]
    wanted: Callable[[], bool]
    finished: Callable[[str | None, bool], None]


class _SettingQueue:
    """One in-flight write per device/session, including after a wait timeout.

    Only callers explicitly providing an idempotent setting key may replace an
    unsent value. Never cancel/retry a submitted remote write on a UI timeout.
    """

    def __init__(self, key: tuple, client) -> None:
        self.key = key
        self.client = client
        self.pending: deque[_SettingRequest] = deque()

    @classmethod
    def enqueue(cls, key: tuple, client, request: _SettingRequest) -> None:
        replaced = []
        with _setting_queues_lock:
            queue = _setting_queues.get(key)
            start = queue is None
            if queue is None:
                queue = cls(key, client)
                _setting_queues[key] = queue
            if request.key is not None:
                replaced = [waiting for waiting in queue.pending if waiting.key == request.key]
                queue.pending = deque(
                    waiting for waiting in queue.pending if waiting.key != request.key
                )
                queue.pending.append(request)
            else:
                queue.pending.append(request)
        for waiting in replaced:
            if waiting.current() and waiting.wanted():
                waiting.finished("Not sent; a newer pending value replaced this change.", False)
        if start:
            try:
                threading.Thread(target=queue._run, daemon=True).start()
            except Exception as exc:
                _log.debug("Could not start camera setting worker: %s", exc)
                with _setting_queues_lock:
                    _setting_queues.pop(key, None)
                    waiting = list(queue.pending)
                    queue.pending.clear()
                for queued in waiting:
                    if queued.current() and queued.wanted():
                        queued.finished(
                            "Not sent; the save worker could not start. Try again.", False
                        )

    async def _invoke(self, request: _SettingRequest):
        if not request.current() or not request.wanted():
            raise RuntimeError("The Ring session or settings window changed")
        return await request.invoke()

    def _run(self) -> None:
        while True:
            with _setting_queues_lock:
                if not self.pending:
                    _setting_queues.pop(self.key, None)
                    return
                request = self.pending.popleft()
            if not request.current() or not request.wanted():
                continue
            try:
                command = self._invoke(request)
                try:
                    future = self.client.submit(command)
                except BaseException:
                    command.close()
                    raise
                try:
                    future.result(timeout=_SETTING_TIMEOUT)
                except FutureTimeout:
                    if future.done():
                        # Completion can race the local wait deadline.
                        future.result()
                    else:
                        request.finished(
                            "Ring has not confirmed this change. Waiting for its outcome.", True
                        )
                        # Hold subsequent writes until the actual request resolves.
                        # Closing a window must not admit overlapping writes.
                        while request.current():
                            try:
                                future.result(timeout=0.25)
                                break
                            except FutureTimeout:
                                if future.done():
                                    future.result()
                                    break
                        else:
                            continue
                if request.current():
                    request.finished(None, False)
            except Exception as exc:
                _log.debug("Camera setting write failed: %s", exc)
                if request.current():
                    accepted = getattr(exc, "accepted", False) is True
                    uncertain = accepted or isinstance(
                        exc, TimeoutError | RingTimeout | _DoorbellReadbackError
                    )
                    request.finished(
                        "Not sent. This setting is no longer available on this camera."
                        if isinstance(exc, _SettingUnavailable)
                        else "Request sent. Ring has not confirmed the new setting."
                        if isinstance(exc, _DoorbellReadbackError)
                        else "Ring accepted this change, but its motion setting is unknown. "
                        "Previews stay hidden until Ring verifies motion detection."
                        if accepted
                        else "Ring timed out; the change may have been applied. "
                        "Check the camera before trying again."
                        if uncertain
                        else "Ring could not confirm this change. "
                        "Check the connection and camera, then try again.",
                        uncertain,
                    )
                    if uncertain:
                        with _setting_queues_lock:
                            waiting = list(self.pending)
                            self.pending.clear()
                        for queued in waiting:
                            if queued.current() and queued.wanted():
                                queued.finished(
                                    "Not sent because an earlier change has an uncertain outcome. "
                                    "Check the camera before trying again.",
                                    False,
                                )


@dataclass(frozen=True)
class CameraSetting:
    """Description of a setting that applies to a Ring camera-like device."""

    key: str
    title: str
    description: str


def camera_setting_specs(device: Any) -> list[CameraSetting]:
    """Return configurable settings supported by *device* through ring-doorbell."""
    specs: list[CameraSetting] = []
    if device_names.device_key(device) is not None:
        specs.append(
            CameraSetting(
                "nickname",
                "Device Nickname",
                "Halo-only name used throughout the application.",
            )
        )
    if _supports_motion_detection(device):
        specs.append(
            CameraSetting(
                "motion_detection",
                "Motion Detection",
                "Ring motion detection is enabled for this camera.",
            )
        )

    if _is_doorbell(device):
        if callable(getattr(device, "async_set_volume", None)):
            specs.append(
                CameraSetting(
                    "doorbell_volume",
                    "Doorbell Volume",
                    "Volume used by this Ring doorbell.",
                )
            )
        chime_type = _safe_getattr(device, "existing_doorbell_type")
        if chime_type in _CHIME_TYPES and callable(
            getattr(device, "async_set_existing_doorbell_type", None)
        ):
            specs.append(
                CameraSetting(
                    "chime_type",
                    "In-Home Chime Type",
                    "Existing in-home chime wiring connected to this doorbell.",
                )
            )
        if chime_type in {"Mechanical", "Digital"} and callable(
            getattr(device, "async_set_existing_doorbell_type_enabled", None)
        ):
            specs.append(
                CameraSetting(
                    "chime_enabled",
                    "In-Home Chime",
                    "Ring may ring the existing in-home chime.",
                )
            )
        if chime_type == "Digital" and callable(
            getattr(device, "async_set_existing_doorbell_type_duration", None)
        ):
            specs.append(
                CameraSetting(
                    "chime_duration",
                    "Digital Chime Duration",
                    "How long the digital in-home chime rings.",
                )
            )

    return specs


class CameraSettingsWindow(Adw.ApplicationWindow):
    """Non-modal settings window for one Ring camera or doorbell."""

    def __init__(
        self,
        device: Any,
        *,
        on_nickname_changed: Callable[[], None] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(
            title="Camera Settings",
            default_width=560,
            default_height=620,
            **kwargs,
        )
        self.set_size_request(360, 420)
        self.device = device
        self._owner = get_client()
        self._generation = getattr(self._owner, "_published_generation", None)
        self._device_id = device.id
        self._family = device.family
        self._privacy_watch = None
        self._motion_row = None
        self._motion_switch = None
        self._on_nickname_changed = on_nickname_changed
        self._loading = False
        self._closed = False
        self._setting_serial = 0
        self._status_row: Adw.ActionRow | None = None
        self.connect("close-request", self._on_close_request)
        if self._current_device() is not device:
            self._retire()
            return
        self._build_ui()
        self._show_settings()
        self._privacy_watch = camera_privacy.PrivacyWatch(self._refresh_camera)

    def _session_current(self) -> bool:
        return (
            self._owner is not None
            and self._generation is not None
            and get_client() is self._owner
            and self._owner._published_generation == self._generation
            and not self._owner._stopped
        )

    def _current_device(self):
        if self._session_current():
            device = self._owner.get_device_by_id(self._device_id)
            if device is not None and device.family == self._family:
                return device
        return None

    def _retire(self):
        if not self._closed:
            self._closed = True
            GLib.idle_add(self.close)

    def _refresh_camera(self):
        if self._closed:
            return
        device = self._current_device()
        if device is None:
            self._retire()
            return
        self.device = device
        self._render_motion(device)

    def _render_motion(self, device):
        if self._motion_switch is None:
            return
        observed = self._owner.camera_privacy.view(device).motion_allowed
        self._motion_row.set_subtitle(
            "Waiting for Ring to verify motion detection."
            if observed is None
            else f"Ring reports motion detection is {'on' if observed else 'off'}."
        )
        self._motion_switch.set_visible(observed is not None)
        if observed is not None:
            self._motion_switch.handler_block(self._motion_handler)
            try:
                self._motion_switch.set_active(observed)
            finally:
                self._motion_switch.handler_unblock(self._motion_handler)

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        self._header = Adw.HeaderBar()
        toolbar_view.add_top_bar(self._header)

        self._back_btn = Gtk.Button(
            icon_name="go-previous-symbolic",
            tooltip_text="Back to Camera Settings",
            visible=False,
        )
        self._back_btn.connect("clicked", lambda *_: self._show_settings())
        self._header.pack_start(self._back_btn)

        self._info_btn = Gtk.Button(
            icon_name="dialog-information-symbolic",
            tooltip_text="Device Info",
        )
        self._info_btn.connect("clicked", lambda *_: self._show_device_info())
        self._header.pack_end(self._info_btn)

        self._stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
            hexpand=True,
            vexpand=True,
        )
        toolbar_view.set_content(self._stack)

    def _show_settings(self) -> None:
        self.set_title("Camera Settings")
        self._back_btn.set_visible(False)
        self._info_btn.set_visible(True)
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        )
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            margin_top=14,
            margin_bottom=14,
            margin_start=14,
            margin_end=14,
        )
        scrolled.set_child(content)

        overview = Adw.PreferencesGroup(title=device_names.display_name(self.device, "Camera"))
        model = _safe_getattr(self.device, "model") or "Ring camera"
        overview.add(_info_row("Device", model))
        overview.add(_info_row("Ring Device Name", device_names.ring_name(self.device)))
        content.append(overview)

        specs = camera_setting_specs(self.device)
        if specs:
            group = Adw.PreferencesGroup(title="Settings")
            self._loading = True
            for spec in specs:
                row = self._build_setting_row(spec)
                if row is not None:
                    group.add(row)
            self._loading = False
            content.append(group)
        else:
            status = Adw.StatusPage(
                icon_name="preferences-system-symbolic",
                title="No configurable camera settings",
                description="Ring does not expose editable settings for this device through Halo.",
                vexpand=True,
            )
            content.append(status)

        status_group = Adw.PreferencesGroup(title="Status")
        self._status_row = _info_row("Last Change", "No changes made")
        status_group.add(self._status_row)
        content.append(status_group)

        self._set_stack_child(scrolled, "settings")

    def _show_device_info(self) -> None:
        self.set_title("Device Info")
        self._back_btn.set_visible(True)
        self._info_btn.set_visible(False)

        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        )
        scrolled.set_child(CameraInfoContent(self.device))
        self._set_stack_child(scrolled, "info")

    def _set_stack_child(self, widget: Gtk.Widget, name: str) -> None:
        old = self._stack.get_child_by_name(name)
        if old is not None:
            self._stack.remove(old)
        self._stack.add_named(widget, name)
        self._stack.set_visible_child_name(name)

    def _build_setting_row(self, spec: CameraSetting) -> Gtk.Widget | None:
        if spec.key == "nickname":
            row = Adw.ActionRow(title=spec.title, subtitle=spec.description)
            nickname = device_names.get_nickname(self.device)
            if device_names.read_failed():
                row.set_subtitle(
                    "Could not read nicknames. Restore the nickname file to edit them."
                )
                row.set_sensitive(False)
                return row
            entry = Gtk.Entry(
                text=nickname,
                placeholder_text=device_names.ring_name(self.device),
                hexpand=True,
                valign=Gtk.Align.CENTER,
            )
            entry.connect("activate", self._on_nickname_activate)
            row.add_suffix(entry)
            save_btn = Gtk.Button(
                icon_name="document-save-symbolic",
                tooltip_text="Save nickname",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            save_btn.connect("clicked", self._on_nickname_save_clicked, entry)
            row.add_suffix(save_btn)
            reset_btn = Gtk.Button(
                icon_name="edit-clear-symbolic",
                tooltip_text="Clear nickname",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            reset_btn.connect("clicked", self._on_nickname_reset, entry)
            row.add_suffix(reset_btn)
            row.set_activatable_widget(entry)
            return row
        if spec.key == "motion_detection":
            self._motion_row = Adw.ActionRow(title=spec.title)
            self._motion_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
            self._motion_row.add_suffix(self._motion_switch)
            self._motion_row.set_activatable_widget(self._motion_switch)
            self._motion_handler = self._motion_switch.connect(
                "notify::active", self._on_motion_detection_changed
            )
            self._render_motion(self.device)
            return self._motion_row
        if spec.key == "doorbell_volume":
            return self._spin_row(
                spec,
                int(_safe_getattr(self.device, "volume") or 0),
                0,
                11,
                self._on_volume_changed,
            )
        if spec.key == "chime_type":
            row = Adw.ActionRow(title=spec.title, subtitle=spec.description)
            dropdown = Gtk.DropDown.new_from_strings(list(_CHIME_TYPES))
            selected = _chime_type_index(_safe_getattr(self.device, "existing_doorbell_type"))
            dropdown.set_selected(selected)
            dropdown.connect("notify::selected", self._on_chime_type_changed)
            row.add_suffix(dropdown)
            row.set_activatable_widget(dropdown)
            return row
        if spec.key == "chime_enabled":
            row = Adw.SwitchRow(title=spec.title, subtitle=spec.description)
            row.set_active(bool(_safe_getattr(self.device, "existing_doorbell_type_enabled")))
            row.connect("notify::active", self._on_chime_enabled_changed)
            return row
        if spec.key == "chime_duration":
            return self._spin_row(
                spec,
                int(_safe_getattr(self.device, "existing_doorbell_type_duration") or 0),
                0,
                10,
                self._on_chime_duration_changed,
            )
        return None

    def _spin_row(
        self,
        spec: CameraSetting,
        value: int,
        lower: int,
        upper: int,
        callback: Callable[[Gtk.SpinButton], None],
    ) -> Adw.ActionRow:
        row = Adw.ActionRow(title=spec.title, subtitle=spec.description)
        adjustment = Gtk.Adjustment(
            value=value,
            lower=lower,
            upper=upper,
            step_increment=1,
            page_increment=1,
        )
        spin = Gtk.SpinButton(adjustment=adjustment, numeric=True, valign=Gtk.Align.CENTER)
        spin.connect("value-changed", callback)
        row.add_suffix(spin)
        row.set_activatable_widget(spin)
        return row

    def _on_motion_detection_changed(self, switch: Gtk.Switch, _param) -> None:
        if self._loading or self._closed:
            return
        device = self._current_device()
        if device is None:
            self._retire()
            return
        desired = switch.get_active()
        previous = self._owner.camera_privacy.view(device).motion_allowed
        self._render_motion(device)
        if previous is None or desired is previous:
            return
        observed = None

        async def write(device):
            nonlocal observed
            observed = await self._owner._async_camera_privacy_setting(
                device, desired, wanted=lambda: not self._closed
            )

        def display_result(device):
            self._render_motion(device)
            state = "on" if observed else "off"
            if observed is desired:
                return f"Ring confirmed motion detection is {state}."
            return f"Ring accepted the request but reports motion detection is still {state}."

        self._apply_setting(
            "Motion Detection", write, display_result, setting_key="motion_detection"
        )

    def _on_nickname_activate(self, entry: Gtk.Entry) -> None:
        self._save_nickname(entry.get_text())

    def _on_nickname_save_clicked(self, _button: Gtk.Button, entry: Gtk.Entry) -> None:
        self._save_nickname(entry.get_text())

    def _on_nickname_reset(self, _button: Gtk.Button, entry: Gtk.Entry) -> None:
        entry.set_text("")
        self._save_nickname("")

    def _save_nickname(self, value: str) -> None:
        device = self._current_device()
        if self._closed or device is None:
            self._retire()
            return
        try:
            device_names.set_nickname(device, value)
        except Exception as exc:
            self._set_status(f"Device Nickname failed: {exc}")
            return
        if self._on_nickname_changed is not None:
            self._on_nickname_changed()
        self._show_settings()
        self._set_status("Device Nickname saved" if value.strip() else "Device Nickname cleared")

    def _on_volume_changed(self, spin: Gtk.SpinButton) -> None:
        if not self._loading:
            self._apply_doorbell_setting(
                "doorbell_volume", "Doorbell Volume", int(spin.get_value()), "async_set_volume"
            )

    def _on_chime_type_changed(self, dropdown: Gtk.DropDown, _param) -> None:
        if not self._loading and dropdown.get_selected() < len(_CHIME_TYPES):
            self._apply_doorbell_setting(
                "chime_type",
                "In-Home Chime Type",
                int(dropdown.get_selected()),
                "async_set_existing_doorbell_type",
            )

    def _on_chime_enabled_changed(self, row: Adw.SwitchRow, _param) -> None:
        if not self._loading:
            self._apply_doorbell_setting(
                "chime_enabled",
                "In-Home Chime",
                row.get_active(),
                "async_set_existing_doorbell_type_enabled",
            )

    def _on_chime_duration_changed(self, spin: Gtk.SpinButton) -> None:
        if not self._loading:
            self._apply_doorbell_setting(
                "chime_duration",
                "Digital Chime Duration",
                int(spin.get_value()),
                "async_set_existing_doorbell_type_duration",
            )

    def _apply_doorbell_setting(self, key, title, value, setter):
        async def write(device):
            # A change to wiring type may have preceded this queued edit.
            if not any(spec.key == key for spec in camera_setting_specs(device)):
                raise _SettingUnavailable
            await getattr(device, setter)(value)

        def display_result(device):
            observed = _doorbell_value(device, key)
            if observed is None:
                return f"{title}: Request sent. Ring has not confirmed the new setting."
            if key == "chime_type":
                label = _CHIME_TYPES[observed]
            elif key == "chime_enabled":
                label = "On" if observed else "Off"
            elif key == "chime_duration":
                label = f"{observed} s"
            else:
                label = str(observed)
            if observed == value:
                return f"{title}: Ring confirmed {label}."
            return f"{title}: Request sent, but Ring reports {label}."

        self._apply_setting(
            title,
            write,
            display_result,
            refresh_settings=True,
            setting_key=key,
            verify_doorbell=True,
        )

    def _apply_setting(
        self,
        title: str,
        coroutine_factory: Callable[[Any], Any],
        local_update: Callable[[Any], str | None],
        *,
        refresh_settings: bool = False,
        success_detail: str | None = None,
        setting_key: str | None = None,
        verify_doorbell: bool = False,
    ) -> None:
        if self._closed or self._current_device() is None:
            self._retire()
            return

        self._setting_serial += 1
        serial = self._setting_serial
        self._set_status(f"Waiting to save {title}...")

        def checking():
            if not self._closed and self._session_current() and serial == self._setting_serial:
                self._set_status(f"{title}: Request sent. Checking with Ring…")
            return GLib.SOURCE_REMOVE

        async def invoke():
            device = self._current_device()
            if self._closed or device is None:
                raise RuntimeError("The camera or Ring session changed")
            await coroutine_factory(device)
            if verify_doorbell and self._session_current():
                GLib.idle_add(checking)
                # A forced inventory read starts after the setter. Never write
                # the requested value into the SDK's cached device attributes.
                try:
                    await self._owner._async_refresh_devices(None, -1)
                except Exception as exc:
                    raise _DoorbellReadbackError from exc
                if _doorbell_value(self._current_device(), setting_key) is None:
                    raise _DoorbellReadbackError

        def update_display():
            device = self._current_device()
            if device is None:
                self._retire()
                return None
            self.device = device
            return local_update(device)

        def finished(error: str | None, uncertain: bool) -> None:
            GLib.idle_add(
                self._finish_queued_setting,
                serial,
                self._session_current,
                title,
                error,
                uncertain,
                update_display,
                refresh_settings,
                success_detail,
            )

        key = (id(self._owner), self._generation, self._family, self._device_id)
        _SettingQueue.enqueue(
            key,
            self._owner,
            _SettingRequest(
                setting_key,
                invoke,
                self._session_current,
                lambda: not self._closed,
                finished,
            ),
        )

    def _finish_queued_setting(
        self,
        serial,
        current,
        title,
        error,
        uncertain,
        local_update,
        refresh_settings,
        success_detail,
    ) -> bool:
        if self._closed or not current() or serial != self._setting_serial:
            return GLib.SOURCE_REMOVE
        if error is None:
            try:
                success_detail = local_update() or success_detail
            except Exception as exc:
                _log.debug("Could not refresh the setting display: %s", exc)
                error = "The display could not refresh. Reopen settings."
        if uncertain:
            self._set_status(f"{title}: {error} No automatic retry.")
            return GLib.SOURCE_REMOVE
        return self._finish_apply(title, error, refresh_settings, success_detail)

    def _on_close_request(self, *_args) -> bool:
        self._closed = True
        if self._privacy_watch is not None:
            self._privacy_watch.close()
            self._privacy_watch = None
        return False

    def _finish_apply(
        self,
        title: str,
        error: str | None,
        refresh_settings: bool,
        success_detail: str | None,
    ) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        if refresh_settings:
            self._show_settings()
        if error:
            if error.startswith("Not sent"):
                self._set_status(f"{title}: {error}")
            else:
                self._set_status(f"{title} could not be confirmed: {error}")
        else:
            self._set_status(success_detail or f"{title} saved")
        return GLib.SOURCE_REMOVE

    def _set_status(self, text: str) -> None:
        if self._status_row is not None:
            self._status_row.set_subtitle(GLib.markup_escape_text(text))


def _supports_motion_detection(device: Any) -> bool:
    setter = getattr(device, "async_set_motion_detection", None)
    if not callable(setter):
        return False
    checker = getattr(device, "has_capability", None)
    if not callable(checker):
        return True
    try:
        return bool(checker("motion_detection"))
    except Exception:
        return True


def _is_doorbell(device: Any) -> bool:
    family = _safe_getattr(device, "family")
    return family in {"doorbots", "authorized_doorbots"}


def _chime_type_index(value: Any) -> int:
    try:
        return _CHIME_TYPES.index(value)
    except ValueError:
        return _CHIME_TYPES.index("Not Present")


def _safe_getattr(device: Any, name: str) -> Any:
    try:
        return getattr(device, name, None)
    except Exception:
        return None


def _doorbell_value(device, key):
    """Read an actual Ring value without SDK fallback defaults or coercion."""
    attrs = _safe_getattr(device, "_attrs")
    settings = attrs.get("settings") if isinstance(attrs, dict) else None
    if not isinstance(settings, dict):
        return None
    if key == "doorbell_volume":
        volume = settings.get("doorbell_volume")
        return volume if type(volume) is int and 0 <= volume <= 11 else None
    chime = settings.get("chime_settings")
    if not isinstance(chime, dict):
        return None
    wiring = chime.get("type")
    if type(wiring) is not int or wiring not in range(len(_CHIME_TYPES)):
        return None
    if key == "chime_type":
        return wiring
    if key == "chime_enabled" and wiring in (0, 1):
        value = chime.get("enable")
        return bool(value) if type(value) in (bool, int) and value in (0, 1) else None
    if key == "chime_duration" and wiring == 1:
        duration = chime.get("duration")
        return duration if type(duration) is int and 0 <= duration <= 10 else None
    return None


def _info_row(title: str, value: Any) -> Adw.ActionRow:
    row = Adw.ActionRow(title=title)
    row.set_subtitle(GLib.markup_escape_text(_format_value(value)))
    return row


def _format_value(value: Any) -> str:
    if value is None:
        return "Unknown"
    text = str(value)
    return text if text else "Unknown"
