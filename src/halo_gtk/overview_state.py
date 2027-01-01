"""Read-only presentation of cached security state for the Overview page."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from halo_gtk.alarm.models import (
    AlarmAccountSnapshot,
    AlarmInventoryStatus,
    AlarmMode,
    AlarmPhase,
    AlarmServiceStatus,
    AlarmSignal,
)


@dataclass(frozen=True, slots=True)
class SecuritySummary:
    title: str
    detail: str
    severity: str = "neutral"


def signal_label(signal: AlarmSignal) -> str:
    return {
        AlarmSignal.NONE: "Alarm",
        AlarmSignal.BURGLAR: "Burglar alarm",
        AlarmSignal.FIRE: "Fire alarm",
        AlarmSignal.CARBON_MONOXIDE: "Carbon monoxide alarm",
        AlarmSignal.FIRE_OR_CARBON_MONOXIDE: "Fire or carbon monoxide alarm",
        AlarmSignal.PANIC: "Panic alarm",
        AlarmSignal.UNKNOWN: "Alarm",
        AlarmSignal.UNRECOGNIZED: "Unrecognised alarm state",
    }[signal]


def last_alarm_title(report: tuple[AlarmSignal, float]) -> str:
    signal, received_at = report
    return f"Last reported: {signal_label(signal)} at {datetime.fromtimestamp(received_at):%H:%M}"


def security_summary(snapshot: AlarmAccountSnapshot | None, *, signed_in: bool) -> SecuritySummary:
    """Never infer safety or camera privacy from a cached alarm mode."""
    if not signed_in:
        return SecuritySummary(
            "Welcome to Halo", "Sign in to see your cameras and security devices."
        )
    if snapshot is None or not snapshot.locations:
        if snapshot is not None and snapshot.status is AlarmServiceStatus.NO_SYSTEM:
            return SecuritySummary(
                "Your cameras, together", "Open a camera to watch, or browse Activity."
            )
        return SecuritySummary(
            "Security status unavailable", "Open Security for connection details."
        )
    locations = snapshot.locations
    alarming = [loc for loc in locations if loc.active_signals]
    if alarming:
        names = ", ".join(loc.name or "Ring location" for loc in alarming)
        return SecuritySummary(
            "Alarm reported", f"{names} · Open Security for current details.", "error"
        )
    retained = [loc for loc in locations if loc.last_alarm]
    if retained:
        latest = max(retained, key=lambda loc: loc.last_alarm[1])
        return SecuritySummary(
            last_alarm_title(latest.last_alarm),
            f"{latest.name or 'Ring location'} · Current alarm status unconfirmed. Check Ring.",
            "warning",
        )
    locations = tuple(loc for loc in locations if not loc.lighting_only)
    if not locations:
        return SecuritySummary("Smart Lighting", "Open Devices to manage lights and groups.")
    current = []
    missing = []
    for loc in locations:
        if loc.panel_current:
            current.append(loc)
        else:
            missing.append(loc.name)
    unavailable = ""
    if len(missing) == 1:
        unavailable = f"{missing[0] or '1 location'} unavailable"
    elif missing:
        unavailable = f"{len(missing)} locations unavailable"
    if not current:
        return SecuritySummary("Security status needs attention", unavailable, "warning")
    if snapshot.status not in {
        AlarmServiceStatus.ONLINE,
        AlarmServiceStatus.DEGRADED,
    }:
        return SecuritySummary(
            "Security status needs attention",
            "Some observations are unavailable or out of date.",
            "warning",
        )
    note = f" · {unavailable}" if unavailable else ""
    if any(
        loc.inventory is not AlarmInventoryStatus.COMPLETE
        or any(asset.stale for asset in loc.assets)
        for loc in current
    ):
        note += " · Some devices unavailable"
    for phase, title, detail in (
        (AlarmPhase.ENTRY_DELAY, "Entry delay", "Check the alarm in Security."),
        (AlarmPhase.EXIT_DELAY, "Alarm arming", "Waiting for the confirmed mode."),
    ):
        transitioning = [loc for loc in current if loc.phase is phase]
        if transitioning:
            names = ", ".join(loc.name or "Ring Alarm" for loc in transitioning)
            return SecuritySummary(title, f"{names} · {detail}{note}", "warning")
    if len(current) > 1:
        return SecuritySummary(
            f"{len(locations)} security locations",
            f"Open Security to check each location's reported mode.{note}",
            "warning" if note else "neutral",
        )
    loc = current[0]
    name = loc.name or "Ring Alarm"
    if loc.phase is not AlarmPhase.IDLE or loc.mode is AlarmMode.UNKNOWN:
        return SecuritySummary(
            "Alarm state unknown", f"{name} · Open Security for details.{note}", "warning"
        )
    title = {
        AlarmMode.DISARMED: "Alarm disarmed",
        AlarmMode.HOME: "Armed · Home",
        AlarmMode.AWAY: "Armed · Away",
    }[loc.mode]
    return SecuritySummary(
        title,
        f"{name} · Reported by Ring{note}",
        "warning" if note else "neutral" if loc.mode is AlarmMode.DISARMED else "success",
    )
