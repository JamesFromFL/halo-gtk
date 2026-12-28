"""Validate Ring inventory before the SDK folds multiple families into one ID map."""

from collections import Counter

from halo_gtk.camera_privacy import CAMERA_FAMILIES


def _inventory_keys(index):
    """Compare raw rows before updating the SDK's mutable backing store."""
    return {
        (family, device_id): (row.get("kind"), row.get("device_id"), row.get("hardware_id"))
        for family, records in index.items()
        if family in CAMERA_FAMILIES or family in {"chimes", "other"}
        for device_id, row in records.items()
    }


def reconcile_inventory(ring, raw: dict) -> None:
    """Publish the current inventory without disrupting unchanged cameras.

    The pinned SDK caches a collection and each camera owns its WebRTC
    sessions. Rebuild both SDK indexes together on membership changes. Only
    retain wrappers from this Ring instance with the same physical identity.
    A changed or removed camera must lose its grants at the next receipt.
    """
    from ring_doorbell.ring import RingDevices

    indexed = index_inventory(raw)
    old = ring._devices
    previous, current = _inventory_keys(ring.devices_data), _inventory_keys(indexed)
    if old is not None and previous != current:
        replacement = RingDevices(ring, indexed)
        for family in CAMERA_FAMILIES:
            existing = {camera.id: camera for camera in old[family]}
            cameras = replacement[family]
            for position, camera in enumerate(cameras):
                key = family, camera.id
                if camera.id in existing and previous.get(key) == current[key]:
                    keep = existing[camera.id]
                    cameras[position] = keep
                    if replacement._all_devices.get(camera.id) is camera:
                        replacement._all_devices[camera.id] = keep
        ring._devices = replacement
    ring.devices_data = indexed


def index_inventory(raw: dict) -> dict:
    """Exclude every ambiguous camera, even when one row appears authorized.

    Keep malformed ancillary rows out of SDK construction. Discovery for Alarm
    hubs uses the untouched raw lists and validates membership independently.
    """
    result = {}
    occurrences = Counter()
    for family, records in raw.items():
        indexed = result[family] = {}
        if not isinstance(records, list):
            continue
        for row in records:
            if not isinstance(row, dict):
                continue
            device_id = row.get("id")
            if type(device_id) not in (int, str):
                continue
            if family in CAMERA_FAMILIES:
                occurrences[str(device_id)] += 1
                if type(device_id) is not int or device_id <= 0:
                    continue
            if not isinstance(row.get("kind", ""), str):
                continue
            indexed[device_id] = row.copy()

    for family in CAMERA_FAMILIES:
        if family in result:
            result[family] = {
                key: row for key, row in result[family].items() if occurrences[str(key)] == 1
            }
    return result
