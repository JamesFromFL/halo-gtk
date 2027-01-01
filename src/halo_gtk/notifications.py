"""libnotify-based desktop notification helpers."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, replace
from html import escape
from math import isfinite
from typing import TYPE_CHECKING

from halo_gtk import activation, device_names, notification_rules
from halo_gtk import config as _config
from halo_gtk.alarm.events import AlarmEvent
from halo_gtk.camera_privacy import PrivacyLease, PrivacyWatch
from halo_gtk.ring_events import event_field, normalized_event_kind

if TYPE_CHECKING:
    from halo_gtk.ring_client import RingClient

_log = logging.getLogger(__name__)

_notify_available: bool | None = None
_active_notifications: list = []

# Bounded worker pool for notification enrichment so an event burst (alarm /
# rapid motion) can't spawn unbounded daemon threads doing heavy network I/O.
_NOTIFY_WORKERS = 2
_NOTIFY_QUEUE_MAX = 32
_notify_queue: queue.Queue | None = None
_notify_lock = threading.Lock()
_alarm_notifications: list = []

# libnotify calls the session bus synchronously. Serialize all calls on one
# daemon, replacing outstanding work for a banner when it is withdrawn.
_desktop_pending = OrderedDict()
_desktop_condition = threading.Condition()
_desktop_thread = None
_desktop_busy = False


def _desktop_worker():
    global _desktop_busy
    while True:
        with _desktop_condition:
            _desktop_condition.wait_for(lambda: bool(_desktop_pending))
            _, callback = _desktop_pending.popitem(last=False)
            _desktop_busy = True
        try:
            callback()
        except Exception as exc:
            _log.warning("Desktop notification failed (%s)", type(exc).__name__)
        finally:
            del callback
            with _desktop_condition:
                _desktop_busy = False
                _desktop_condition.notify_all()


def drain_desktop(timeout=0.5):
    """Give pending withdrawals a bounded chance to finish during application exit."""
    with _desktop_condition:
        return _desktop_condition.wait_for(
            lambda: not _desktop_busy and not _desktop_pending, timeout
        )


def _current_owner(generation):
    from halo_gtk.ring_client import _is_active_client_generation, get_client

    client = get_client()
    if (
        client is not None
        and client.is_authenticated
        and _is_active_client_generation(client, generation)
    ):
        return client
    return None


def _desktop_submit(notification, callback):
    global _desktop_thread
    with _desktop_condition:
        if _desktop_thread is None:
            worker = threading.Thread(
                target=_desktop_worker, name="halo-desktop-notify", daemon=True
            )
            worker.start()
            _desktop_thread = worker
        key = id(notification)
        # Only a first show may be omitted under overload. Updates strip
        # private content, and withdrawals must never evict one another.
        if (
            key not in _desktop_pending
            and len(_desktop_pending) >= 512
            and not getattr(notification, "_halo_submitted", False)
        ):
            return
        notification._halo_submitted = True
        _desktop_pending[key] = callback
        _desktop_condition.notify()


def _desktop_close(notification):
    _desktop_submit(notification, notification.close)


def _desktop_show(notification, target, update=None):
    def show():
        from gi.repository import GLib

        if notification not in _active_notifications:
            return
        if (
            isinstance(target, AlarmNotificationTarget)
            and _current_owner(target.generation) is None
        ):
            return
        if isinstance(
            target, CameraNotificationTarget
        ) and not target.client.camera_notification_current(
            target.generation, target.preview_lease
        ):
            GLib.idle_add(_camera_notifications.withdraw_retired)
            return
        try:
            if update is not None:
                update()
            notification.show()
        except Exception:
            GLib.idle_add(_camera_notifications.close, notification)
            raise

    _desktop_submit(notification, show)


def _downgrade(notification, basic):
    def update():
        notification.clear_hints()
        notification.clear_actions()
        title = "Doorbell ring" if basic.kind == "ding" else "Camera activity"
        notification.update(title, "", "security-high")

    _desktop_show(notification, basic, update)


@dataclass(frozen=True)
class CameraNotificationTarget:
    client: RingClient
    generation: int
    preview_lease: PrivacyLease | None
    device_id: int | None
    event_id: int | None
    expires_at: float
    kind: str | None
    rule_key: str | None
    has_preview: bool = False
    has_summary: bool = False

    def allowed_by_preferences(self, cfg: dict) -> bool:
        return (
            _camera_event_enabled(self.kind, self.rule_key, cfg)
            and (not self.has_preview or cfg.get("notification_preview_images", True))
            and (not self.has_summary or cfg.get("notification_summaries", True))
        )


@dataclass(frozen=True)
class AlarmNotificationTarget:
    generation: int
    location_id: str
    asset_id: str | None = None
    zid: str | None = None
    expires_at: float = 0.0


class _CameraNotifications:
    """Track visible camera alerts while their account and Ring grants are current."""

    def __init__(self):
        self.visible = []
        self.watch = None

    def add(self, notification, target):
        if self.watch is None:
            self.watch = PrivacyWatch(self.withdraw_retired)
        self.visible.append((notification, target))
        if len(self.visible) > 128:
            self.close(self.visible[0][0])

    def remove(self, notification):
        self.visible[:] = [entry for entry in self.visible if entry[0] is not notification]
        if not self.visible and self.watch is not None:
            self.watch.close()
            self.watch = None

    def close(self, notification):
        _desktop_close(notification)
        _drop_notification(notification)

    def withdraw_retired(self):
        for notification, target in tuple(self.visible):
            lease = target.preview_lease
            client = target.client
            if client.camera_notification_current(target.generation, lease):
                continue
            if (
                lease is None
                or not client.camera_notification_current(target.generation, None)
                or client.camera_privacy.view(lease.device).reason != "stale"
            ):
                self.close(notification)
                continue
            # A missed inventory refresh expires media access, not the event.
            basic = replace(target, preview_lease=None, has_preview=False, has_summary=False)
            index = self.visible.index((notification, target))
            self.visible[index] = (notification, basic)
            # Even the initial text-only banner may be queued with a View
            # action tied to the expired grant. Replace that operation too.
            _downgrade(notification, basic)


_camera_notifications = _CameraNotifications()


def apply_camera_notification_preferences(cfg: dict) -> None:
    """Withdraw only visible camera banners whose event or displayed content is now disabled."""
    for notification, target in tuple(_camera_notifications.visible):
        if not target.allowed_by_preferences(cfg):
            _camera_notifications.close(notification)


def withdraw_camera_notifications() -> None:
    """Close visible camera alerts on the GTK thread before its main loop exits."""
    for notification, _target in tuple(_camera_notifications.visible):
        _camera_notifications.close(notification)


def _ensure_notify() -> bool:
    global _notify_available
    if _notify_available is not None:
        return _notify_available
    try:
        import gi

        gi.require_version("Notify", "0.7")
        from gi.repository import Notify  # type: ignore[attr-defined]

        if not Notify.is_initted():
            Notify.init("Halo")
        _notify_available = True
    except Exception as exc:
        _log.warning("libnotify unavailable: %s", exc)
        _notify_available = False
    return _notify_available


def send_notification(
    summary: str,
    body: str = "",
    icon: str = "security-high",
    *,
    image_bytes: bytes | None = None,
    image_pixbuf=None,
    target: CameraNotificationTarget | AlarmNotificationTarget | None = None,
    urgency: str = "normal",
) -> None:
    """Show a desktop notification via libnotify."""
    if not _ensure_notify():
        if target is not None:
            _log.info("Desktop notification unavailable")
        else:
            _log.info("Notification (no libnotify): %s — %s", summary, body)
        return

    from gi.repository import Notify  # type: ignore[attr-defined]

    notif = Notify.Notification.new(summary, body, icon)
    notif.set_app_name("Halo")
    notify_urgency = Notify.Urgency.CRITICAL if urgency == "critical" else Notify.Urgency.NORMAL
    notif.set_urgency(notify_urgency)

    pixbuf = (
        image_pixbuf
        if image_pixbuf is not None
        else (_pixbuf_from_bytes(image_bytes) if image_bytes else None)
    )
    if pixbuf is not None:
        notif.set_image_from_pixbuf(pixbuf)

    if isinstance(target, AlarmNotificationTarget) or (
        target is not None and target.device_id is not None
    ):
        notif.add_action("view", "View", _on_view_action, target)

    notif.connect("closed", _on_notification_closed)
    _active_notifications.append(notif)
    if isinstance(target, CameraNotificationTarget):
        _camera_notifications.add(notif, target)
    elif isinstance(target, AlarmNotificationTarget):
        _alarm_notifications.append((notif, target))
        if len(_alarm_notifications) > 128:
            old, _old_target = _alarm_notifications[0]
            _desktop_close(old)
            _drop_notification(old)
    _desktop_show(notif, target)


def _pixbuf_from_bytes(image_bytes: bytes):
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        loader = GdkPixbuf.PixbufLoader.new()
        loader.write(image_bytes)
        loader.close()
        return loader.get_pixbuf()
    except Exception as exc:
        _log.debug("Failed to decode notification image: %s", exc)
        return None


def _on_notification_closed(notification, *_) -> None:
    _drop_notification(notification)


def _drop_notification(notification) -> None:
    _camera_notifications.remove(notification)
    with suppress(ValueError):
        _active_notifications.remove(notification)
    _alarm_notifications[:] = [item for item in _alarm_notifications if item[0] is not notification]


def withdraw_alarm_notifications(*, generation=None, location_id=None) -> None:
    """GTK-thread cleanup; logout/revocation also removes already displayed text."""
    for notification, target in tuple(_alarm_notifications):
        if generation is not None and target.generation != generation:
            continue
        if location_id is not None and target.location_id != location_id:
            continue
        _desktop_close(notification)
        _drop_notification(notification)


def alarm_event_enabled(event: AlarmEvent, cfg: dict) -> bool:
    if cfg.get("_critical_alarm_only"):
        return event.critical and event.category == "alarm"
    if not _notifications_enabled(cfg) or not cfg.get("notify_alarm", True):
        return False
    if not notification_rules.allowed(
        cfg,
        notification_rules.device_key("alarm", event.location_id),
        event.category,
        critical=event.critical,
    ):
        return False
    if not notification_rules.allowed(
        cfg,
        notification_rules.alarm_device_key(event.location_id, event.asset_id, event.zid),
        event.category,
        critical=event.critical,
    ):
        return False
    if event.kind == "panel-outage":
        return bool(cfg.get("notify_alarm_connection", True))
    return event.category == "alarm" or (
        event.category in {"mode", "sensor", "health"}
        and bool(cfg.get(f"notify_alarm_{event.category}", False))
    )


def send_alarm_notification(event: AlarmEvent) -> None:
    """Render a typed live observation; history never calls this function."""
    cfg = _config.load()
    if not alarm_event_enabled(event, cfg):
        return
    # Only explicitly opted-in detail includes household/device identifiers.
    summary = "Ring Alarm alert" if event.critical else "Ring Alarm update"
    detail = event.title
    if event.detail:
        detail += f": {event.detail}"
    if cfg.get("alarm_notification_details", False):
        names = " · ".join(name[:256] for name in (event.location_name, event.device_name) if name)
        if names:
            detail = f"{names}\n{detail}"
        custom = cfg.get("custom_alarm_message", "")
        if (
            cfg.get("custom_notification_messages", False)
            and isinstance(custom, str)
            and custom.strip()
        ):
            detail += "\n" + custom.strip()[:512]
    if event.critical:
        detail += "\nUse the Ring app or keypad for critical response."
    send_notification(
        summary,
        escape(detail[:2048], quote=False),
        "security-high-symbolic",
        target=AlarmNotificationTarget(
            event.generation, event.location_id, event.asset_id, event.zid, time.time() + 3600
        ),
        urgency="critical" if event.critical else "normal",
    )


def _on_view_action(
    notification, action: str, target: CameraNotificationTarget | AlarmNotificationTarget
) -> None:
    token = activation.notification_token(notification)
    if isinstance(target, CameraNotificationTarget):
        _camera_notifications.close(notification)
    else:
        _drop_notification(notification)
    _open_notification_target(target, token)


def _open_notification_target(
    target: CameraNotificationTarget | AlarmNotificationTarget, token=None
) -> None:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib

        GLib.idle_add(_open_notification_target_on_main, target, token)
    except Exception as exc:
        _log.debug("Failed to open notification target: %s", exc)


def _open_notification_target_on_main(
    target: CameraNotificationTarget | AlarmNotificationTarget,
    token=None,
) -> bool:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    if isinstance(target, CameraNotificationTarget) and (
        not target.client.camera_notification_current(target.generation, target.preview_lease)
        or not target.allowed_by_preferences(_config.load())
    ):
        return False

    app = Gtk.Application.get_default()
    if app is None:
        return False

    activation.activate(app, token)
    get_main = getattr(app, "get_main_window", None)
    win = get_main() if callable(get_main) else app.get_active_window()
    if win is None:
        return False

    if isinstance(target, AlarmNotificationTarget):
        from halo_gtk.ring_client import get_client

        client = get_client()
        snapshot = client.get_alarm_snapshot() if client is not None else None
        valid = (
            snapshot is not None
            and snapshot.generation == target.generation
            and time.time() < target.expires_at
            and snapshot.find_location(target.location_id) is not None
        )
        if hasattr(win, "open_alarm_location"):
            win.open_alarm_location(
                target.location_id if valid else None,
                asset_id=target.asset_id if valid else None,
                zid=target.zid if valid else None,
            )
        return False

    def navigate():
        if (
            time.time() < target.expires_at
            and hasattr(win, "open_camera_live")
            and win.open_camera_live(target.device_id)
        ):
            return
        if target.event_id is not None and hasattr(win, "open_history_event"):
            win.open_history_event(target.device_id, target.event_id)
        elif hasattr(win, "open_camera_live"):
            win.open_camera_live(target.device_id)

    target.client.apply_camera_notification(target.generation, target.preview_lease, navigate)

    return False


def _notifications_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or _config.load()
    return bool(cfg.get("show_notifications", True))


def _event_device_name(event) -> str:
    fallback = (
        event_field(event, "device_name", None)
        or event_field(event, "doorbot_description", None)
        or "Ring device"
    )
    return device_names.display_name_for_id(event_field(event, "doorbot_id", None), fallback)


def send_ring_notification(event, target: CameraNotificationTarget) -> None:
    """Translate a ring-doorbell event into a desktop notification."""
    cfg = _config.load()
    kind = _event_kind(event)
    # The pinned Python FCM parser does not establish an Alarm event schema.
    # A prefix must not make arm/disarm/silenced messages critical, nor duplicate
    # the dedicated normalized CLAP observation stream.
    if _is_alarm_kind(kind):
        return
    if not _ring_event_enabled(event, cfg):
        return
    _enqueue_notification(event, target)


def _ring_event_enabled(event, cfg: dict) -> bool:
    key = notification_rules.device_key("camera", event_field(event, "doorbot_id", None))
    return _camera_event_enabled(_event_kind(event), key, cfg)


def _camera_event_enabled(kind: str | None, key: str | None, cfg: dict) -> bool:
    return (
        _notifications_enabled(cfg)
        and _event_type_enabled(kind, cfg)
        and notification_rules.allowed(cfg, key, kind)
    )


def _enqueue_notification(event, target: CameraNotificationTarget) -> None:
    """Hand the event to the bounded notification worker pool (lazy-started)."""
    global _notify_queue
    _prepare_ring_notification(event, target, allow_enrichment=False)
    cfg = _config.load()
    if target.preview_lease is None or not (
        cfg.get("notification_preview_images", True) or cfg.get("notification_summaries", True)
    ):
        return

    with _notify_lock:
        if _notify_queue is None:
            _notify_queue = queue.Queue(maxsize=_NOTIFY_QUEUE_MAX)
            for index in range(_NOTIFY_WORKERS):
                try:
                    threading.Thread(
                        target=_notification_worker,
                        args=(_notify_queue,),
                        daemon=True,
                        name=f"halo-notify-{index}",
                    ).start()
                except RuntimeError:
                    if index == 0:
                        _notify_queue = None
                    break
        work_queue = _notify_queue
    if work_queue is None:
        return
    try:
        work_queue.put_nowait((event, target))
    except queue.Full:
        _log.warning("Notification queue full. Keeping the basic alert.")


def _notification_worker(work_queue: queue.Queue) -> None:
    while True:
        event, target = work_queue.get()
        try:
            _prepare_ring_notification(event, target, update_existing=True)
        except Exception as exc:
            _log.debug("Notification worker error: %s", exc)
        finally:
            work_queue.task_done()


def _prepare_ring_notification(
    event,
    target: CameraNotificationTarget,
    *,
    allow_enrichment: bool = True,
    update_existing: bool = False,
) -> None:
    # Re-read queued work: a newly enabled snooze must stop enrichment as well.
    cfg = _config.load()
    kind = _event_kind(event)
    if _is_alarm_kind(kind):
        return
    if not _ring_event_enabled(event, cfg):
        return

    client, lease = target.client, target.preview_lease
    if not client.camera_notification_current(target.generation, lease):
        return
    context = {}
    summaries = cfg.get("notification_summaries", True)
    previews = cfg.get("notification_preview_images", True)
    if allow_enrichment and lease is not None and (summaries or previews):
        try:
            context = client.get_event_notification_context(
                event, lease, include_image=previews, include_summary=summaries
            )
        except Exception as exc:
            _log.debug("Failed to enrich Ring notification: %s", exc)

    # Decode off the GTK thread; the original grant is checked again at handoff.
    image = context.pop("image_bytes", None)
    image_pixbuf = _pixbuf_from_bytes(image) if image else None
    urgency = _notification_urgency(kind)

    try:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        def deliver():
            current_cfg = _config.load()
            if not _ring_event_enabled(event, current_cfg):
                return False
            text_context = context if current_cfg.get("notification_summaries", True) else {}
            summary, body, icon = _ring_notification_text(event, text_context, current_cfg)
            preview = image_pixbuf if current_cfg.get("notification_preview_images", True) else None
            has_summary = bool(text_context.get("description")) and not _custom_notification_body(
                kind, current_cfg
            )

            def present():
                if not update_existing:
                    shown = (
                        replace(target, has_preview=preview is not None, has_summary=has_summary)
                        if allow_enrichment
                        else target
                    )
                    send_notification(
                        summary, body, icon, image_pixbuf=preview, target=shown, urgency=urgency
                    )
                    return
                if preview is None and not has_summary:
                    return
                # Match the exact event, even if a device reuses an ID.
                for index, (notification, current) in enumerate(_camera_notifications.visible):
                    if current is not target:
                        continue
                    shown = replace(
                        target, has_preview=preview is not None, has_summary=has_summary
                    )
                    _camera_notifications.visible[index] = (notification, shown)

                    def update(notification=notification):
                        notification.update(summary, body, icon)
                        if preview is not None:
                            notification.set_image_from_pixbuf(preview)

                    _desktop_show(notification, shown, update)
                    return

            client.apply_camera_notification(target.generation, lease, present)
            return False

        if not allow_enrichment:
            deliver()  # The original event is already on the GTK thread.
        else:
            GLib.idle_add(deliver)
    except Exception as exc:
        _log.debug("Failed to schedule Ring notification: %s", exc)


def _ring_notification_text(
    event,
    context: dict | None = None,
    cfg: dict | None = None,
) -> tuple[str, str, str]:
    context = context or {}
    cfg = cfg or _config.load()
    kind = _event_kind(event)
    # libnotify treats the summary as plain text and the body as markup.
    device_name = _event_device_name(event)
    if kind in {"ding", "motion"}:
        started = event_field(event, "now")
        if type(started) in (float, int, str):
            with suppress(TypeError, ValueError, OverflowError, OSError):
                timestamp = float(started)
                if 0 < timestamp <= time.time() - 60:
                    device_name += time.strftime(" · %Y-%m-%d %H:%M", time.localtime(timestamp))
    body = _custom_notification_body(kind, cfg) or context.get("description")
    body = escape(body, quote=False) if isinstance(body, str) else ""
    fallback = escape(str(kind), quote=False)

    if kind == "ding":
        return (
            f"Doorbell: {device_name}",
            body or "",
            "audio-input-microphone-symbolic",
        )
    if kind == "motion":
        return (
            f"Motion detected: {device_name}",
            body or "",
            "camera-video-symbolic",
        )
    if _is_alarm_kind(kind):
        return (
            f"Alarm alert: {device_name}",
            body or fallback,
            "security-high-symbolic",
        )

    return (
        f"Ring alert: {device_name}",
        body or fallback,
        "security-high-symbolic",
    )


def _event_kind(event) -> str | None:
    return normalized_event_kind(event) or None


def _is_alarm_kind(kind: str | None) -> bool:
    return bool(kind and kind.startswith("alarm"))


def _event_type_enabled(kind: str | None, cfg: dict) -> bool:
    if kind == "ding":
        return bool(cfg.get("notify_doorbell", True))
    if kind == "motion":
        return bool(cfg.get("notify_motion", True))
    if _is_alarm_kind(kind):
        return bool(cfg.get("notify_alarm", True))
    return True


def _custom_notification_body(kind: str | None, cfg: dict) -> str:
    if not cfg.get("custom_notification_messages", False):
        return ""

    if kind == "ding":
        custom = cfg.get("custom_doorbell_message", "")
    elif kind == "motion":
        custom = cfg.get("custom_motion_message", "")
    elif _is_alarm_kind(kind):
        custom = cfg.get("custom_alarm_message", "")
    else:
        custom = ""
    return str(custom).strip()


def _notification_urgency(kind: str | None) -> str:
    return "critical" if _is_alarm_kind(kind) else "normal"


def camera_notification_target(
    event, client: RingClient, generation: int
) -> CameraNotificationTarget:
    """Capture ownership before the event leaves its Ring listener thread."""
    device_id = event_field(event, "doorbot_id", None)
    rule_key = notification_rules.device_key("camera", device_id)
    event_id = event_field(event, "id", None)
    try:
        device_id = int(device_id)
        event_id = int(event_id) if event_id is not None else None
        started_at = float(event_field(event, "now", 0) or 0)
        expires_at = started_at + float(event_field(event, "expires_in", 0) or 0)
        if not isfinite(expires_at):
            raise ValueError("Non-finite event expiry")
    except (ValueError, TypeError, OverflowError):
        # Malformed events still get account-scoped, actionless basic alerts.
        device_id, event_id, expires_at = None, None, 0.0
    lease = (
        client.camera_privacy.acquire_for_id(device_id, "preview")
        if device_id is not None
        else None
    )
    return CameraNotificationTarget(
        client, generation, lease, device_id, event_id, expires_at, _event_kind(event), rule_key
    )
