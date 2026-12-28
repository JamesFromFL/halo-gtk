"""Searchable, read-only projection of this Ring account's cached inventory."""

from __future__ import annotations

from dataclasses import dataclass, field

from halo_gtk import device_names
from halo_gtk.alarm.models import TriState
from halo_gtk.camera_privacy import CAMERA_FAMILIES
from halo_gtk.intercom import KINDS as INTERCOM_KINDS


@dataclass(frozen=True, slots=True)
class DeviceEntry:
    family: str
    title: str
    subtitle: str
    target: tuple
    keywords: str = ""
    camera: object | None = field(default=None, repr=False)

    @property
    def category(self):
        if self.family in CAMERA_FAMILIES:
            return "cameras"
        if self.family in {"beams", "groups"}:
            return "lighting"
        return self.family


@dataclass(frozen=True, slots=True)
class DeviceIndex:
    entries: tuple[DeviceEntry, ...] = ()

    def counts(self):
        physical = [entry for entry in self.entries if entry.family != "groups"]
        return (
            len(physical),
            sum(entry.category == "cameras" for entry in physical),
            sorted({entry.family for entry in physical}),
        )

    def search(self, query, category="all"):
        words = query.casefold().split()
        for entry in self.entries:
            if category not in {"all", entry.category}:
                continue
            text = f"{entry.title} {entry.subtitle} {entry.category} {entry.keywords}".casefold()
            if all(word in text for word in words):
                yield entry


def _text(device, attribute):
    # A cached SDK wrapper can lose its backing row during reconciliation.
    try:
        return str(getattr(device, attribute, "") or "").strip()
    except Exception:
        return ""


def _detail(*parts):
    return " · ".join(dict.fromkeys(str(value) for value in parts if value))


def _cached(snapshot):
    return snapshot and (snapshot.has_inventory or snapshot.complete or snapshot.devices)


def device_index(devices, chimes=None, intercoms=None, *, alarm=None, beams=None, lighting=None):
    """Logical groups count separately. A Beams light has one CLAP identity."""
    entries = []
    locations = {loc.location_id: loc.name for loc in getattr(lighting, "locations", ())}
    for loc in getattr(alarm, "locations", ()):
        if loc.name:
            locations[loc.location_id] = loc.name

    for device in devices:
        family = _text(device, "family") or "other"
        kind = _text(device, "kind")
        if family == "groups" or (family == "chimes" and _cached(chimes)):
            continue
        if family == "intercoms" or (family == "other" and kind in INTERCOM_KINDS):
            if _cached(intercoms):
                continue
            family = "intercoms"
        location = locations.get(_text(device, "location_id"))
        if family in CAMERA_FAMILIES:
            api_id = _text(device, "id")
            category = "Camera" if family == "stickup_cams" else "Doorbell camera"
            entries.append(
                DeviceEntry(
                    family,
                    device_names.display_name(device),
                    _detail(category, _text(device, "model"), location),
                    (int(api_id),)
                    if api_id.isascii() and api_id.isdigit() and len(api_id) <= 20
                    else (),
                    _detail(device_names.ring_name(device), kind),
                    camera=device,
                )
            )
        else:
            # Ancillary SDK rows have no control authority until discovery.
            entries.append(
                DeviceEntry(
                    family,
                    device_names.ring_name(device),
                    _detail(
                        _text(device, "model") or kind or family.capitalize(),
                        location,
                        "Inventory only",
                    ),
                    (),
                )
            )

    for family, snapshot in (("chimes", chimes), ("intercoms", intercoms)):
        for device in getattr(snapshot, "devices", ()):
            entries.append(
                DeviceEntry(
                    family,
                    device.name,
                    _detail(
                        device.model,
                        locations.get(device.location_id),
                        device.connection,
                        "stale" if device.stale else "",
                    ),
                    (device.api_id, device.identity_epoch, snapshot.generation),
                    device.kind,
                )
            )

    lights = set()
    for light in getattr(beams, "lights", ()):
        lights.add(light.identity)
        report = {TriState.ACTIVE: "Reported On", TriState.INACTIVE: "Reported Off"}.get(
            light.reported_on, "Unknown"
        )
        entries.append(
            DeviceEntry(
                "beams",
                light.device.name or "Beams light",
                _detail("Beams light", light.location_name, light.device.room, report),
                (light.identity, light.device.epoch, beams.generation),
            )
        )

    for loc in getattr(alarm, "locations", ()):
        for device in loc.devices:
            identity = (loc.location_id, device.asset_id, device.zid)
            if identity in lights:
                continue
            kind = device.kind.value.replace("-", " ").capitalize()
            state = device.connection
            if device.stale:
                state = "stale"
            elif device.contact != TriState.UNKNOWN:
                state = "Open" if device.contact == TriState.ACTIVE else "Closed"
            elif device.motion != TriState.UNKNOWN:
                state = "Motion" if device.motion == TriState.ACTIVE else "No motion"
            entries.append(
                DeviceEntry(
                    "security",
                    device.name or kind,
                    _detail(kind, loc.name, device.room, state),
                    (*identity, device.epoch, alarm.generation),
                    device.raw_type,
                )
            )

    for loc in getattr(lighting, "locations", ()):
        for group in loc.groups:
            report = "Unknown" if group.report is None else "On" if group.report else "Off"
            entries.append(
                DeviceEntry(
                    "groups",
                    group.name,
                    _detail(
                        "Light group",
                        loc.name,
                        report,
                        "stale" if group.stale or not loc.complete else "",
                    ),
                    (
                        lighting.generation,
                        loc.location_id,
                        loc.identity_epoch,
                        group.group_id,
                        group.identity_epoch,
                    ),
                )
            )
    return DeviceIndex(tuple(entries))


def client_device_index(client, *, alarm=None):
    if client is None or not client.is_authenticated:
        return DeviceIndex()
    return device_index(
        client.all_devices,
        client.get_chime_snapshot(),
        client.get_intercom_snapshot(),
        alarm=alarm if alarm is not None else client.get_alarm_snapshot(),
        beams=client.get_beams_snapshot(),
        lighting=client.get_light_group_snapshot(),
    )
