"""Validate Ring inventory before the SDK folds multiple families into one ID map."""

from collections import Counter

from halo_gtk.camera_privacy import CAMERA_FAMILIES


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
            indexed[device_id] = row

    for family in CAMERA_FAMILIES:
        if family in result:
            result[family] = {
                key: row for key, row in result[family].items() if occurrences[str(key)] == 1
            }
    return result
