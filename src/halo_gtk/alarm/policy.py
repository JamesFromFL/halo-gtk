"""Shared pure Alarm policy facts; transport/admission guards stay in the service."""

from __future__ import annotations

from dataclasses import replace

from halo_gtk.alarm.models import (
    AlarmConnectionStatus,
    AlarmInventoryStatus,
    AlarmLocationSnapshot,
    AlarmMode,
    AlarmPhase,
    AlarmSignal,
    AlarmWriteAuthorization,
    TriState,
)


def phase_allows_target(phase: AlarmPhase, target: AlarmMode) -> bool:
    """Only Disarm can interrupt an entry or exit delay."""
    return phase is AlarmPhase.IDLE or (
        target is AlarmMode.DISARMED and phase in {AlarmPhase.ENTRY_DELAY, AlarmPhase.EXIT_DELAY}
    )


def matches_mode_confirmation(
    location: AlarmLocationSnapshot, target: AlarmMode, review: tuple
) -> bool:
    """Allow an existing dialog to reach the service, never authorize a write."""
    if location.can_set_mode:
        return (
            phase_allows_target(location.phase, target) and location.mode_review(target) == review
        )
    if target is not AlarmMode.DISARMED or location.command_unavailable_reason != "state-stale":
        return False
    panel = location.security_panel
    hub = location.find_asset(panel.asset_id) if panel else None
    # The location masks stale mode and phase. Retained panel fields can only
    # tell us whether it is still worth waiting for a complete inventory.
    return bool(
        panel
        and panel.stale
        and hub
        and hub.stale
        and hub.connection is AlarmConnectionStatus.ONLINE
        and phase_allows_target(panel.phase, target)
        and replace(location, mode=panel.mode, phase=panel.phase).mode_review(target) == review
    )


def authorization_reason(authorization: AlarmWriteAuthorization) -> str | None:
    if authorization is AlarmWriteAuthorization.DENIED:
        return "authorization-denied"
    if authorization is not AlarmWriteAuthorization.ALLOWED:
        return "authorization-unknown"
    return None


def asset_reason(asset, *, check_stale: bool) -> str | None:
    if asset.connection is AlarmConnectionStatus.CELLULAR_BACKUP:
        return "cellular-backup"
    if asset.connection is not AlarmConnectionStatus.ONLINE:
        return "panel-offline"
    if check_stale and asset.stale:
        return "panel-stale"
    if asset.inventory is not AlarmInventoryStatus.COMPLETE:
        return "panel-inventory-incomplete"
    if any(
        not device.stale
        and (device.smoke is TriState.ACTIVE or device.carbon_monoxide is TriState.ACTIVE)
        for device in asset.devices
    ):
        return "life-safety-active"
    return None


def panel_reason(mode, phase, signal, *, faults_valid: bool, alarming_first: bool) -> str | None:
    # The service historically prioritizes active alarms over an unknown mode
    # in its displayed reason. Both layers deny either condition.
    if alarming_first and phase is AlarmPhase.ALARMING:
        return "active-alarm"
    if mode is AlarmMode.UNKNOWN:
        return "mode-unknown"
    if phase is AlarmPhase.ALARMING:
        return "active-alarm"
    if phase is AlarmPhase.UNKNOWN or signal is AlarmSignal.UNKNOWN:
        return "panel-state-unknown"
    if signal is not AlarmSignal.NONE:
        return "active-alarm"
    if not faults_valid:
        return "faulted-device-list-invalid"
    return None
