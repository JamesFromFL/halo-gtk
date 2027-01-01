"""Saved Live Monitoring layouts stored in the user's config directory."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from halo_gtk import profile, storage_paths
from halo_gtk.atomic_io import atomic_write_json

CONFIG_DIR = storage_paths.config_dir()
LAYOUTS_FILE = CONFIG_DIR / "live-monitoring-layouts.json"

DEFAULT_LAYOUT_NAME = "Default"
DEFAULT_LAYOUT_SIZE = "medium"
MAX_LAYOUT_NAME_LENGTH = 50

_CUSTOM_RE = re.compile(r"^Custom (?P<number>\d+)$")
_VALID_SIZES = {"small", "medium", "large"}
_unreadable = None


def read_failed() -> bool:
    return _unreadable == profile.device_file(LAYOUTS_FILE)


def _normalise_ids(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []

    ids: list[int] = []
    seen: set[int] = set()
    for item in value:
        try:
            device_id = int(item)
        except (OverflowError, TypeError, ValueError):
            continue
        if device_id in seen:
            continue
        ids.append(device_id)
        seen.add(device_id)
    return ids


def clean_name(name: str, fallback: str) -> str:
    """Return a persisted layout name with whitespace trimmed and length capped."""
    cleaned = " ".join(str(name).split())[:MAX_LAYOUT_NAME_LENGTH]
    if cleaned:
        return cleaned
    return " ".join(str(fallback).split())[:MAX_LAYOUT_NAME_LENGTH] or "Custom"


def _normalise_layout(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None

    layout_id = str(value.get("id") or "").strip()
    if not layout_id:
        layout_id = uuid.uuid4().hex

    size = str(value.get("size") or DEFAULT_LAYOUT_SIZE)
    if size not in _VALID_SIZES:
        size = DEFAULT_LAYOUT_SIZE

    name = clean_name(str(value.get("name") or ""), "Custom")
    return {
        "id": layout_id,
        "name": name,
        "size": size,
        "order": _normalise_ids(value.get("order")),
        "visible": _normalise_ids(value.get("visible")),
    }


def load_layouts() -> list[dict[str, Any]]:
    """Load saved custom layouts from disk."""
    global _unreadable
    path = profile.device_file(LAYOUTS_FILE)
    try:
        raw_layouts = _existing(path)
    except (OSError, ValueError, RecursionError):
        _unreadable = path
        return []

    _unreadable = None
    layouts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_layouts:
        layout = _normalise_layout(item)
        if layout is None or layout["id"] in seen:
            _unreadable = path
            continue
        if not _valid_layout(item):
            _unreadable = path
        layouts.append(layout)
        seen.add(layout["id"])
    return layouts


def _valid_layout(item):
    return (
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and bool(item["id"].strip())
        and isinstance(item.get("name"), str)
        and isinstance(item.get("size"), str)
        and item["size"] in _VALID_SIZES
        and all(
            isinstance(item.get(key), list) and len(_normalise_ids(item[key])) == len(item[key])
            for key in ("visible", "order")
        )
    )


def _existing(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("layouts"), list):
        raise ValueError("Invalid saved layouts")
    return data["layouts"]


def _validate_existing(path):
    previous = _existing(path)
    if any(not _valid_layout(item) for item in previous) or len(
        {item["id"].strip() for item in previous}
    ) != len(previous):
        raise ValueError("Repair the saved layouts before editing them.")


def delete_all_layouts() -> None:
    """Only an explicit reset can set unreadable data aside."""
    global _unreadable
    path = profile.device_file(LAYOUTS_FILE, writing=True)
    try:
        _validate_existing(path)
    except (ValueError, RecursionError):
        path.rename(path.with_name(f"{path.name}.{uuid.uuid4().hex}.unreadable"))
    else:
        save_layouts([])
    _unreadable = None


def save_layouts(layouts: list[dict[str, Any]]) -> None:
    """Persist custom layouts after validating the existing file."""
    path = profile.device_file(LAYOUTS_FILE, writing=True)
    _validate_existing(path)
    normalised = [
        layout for layout in (_normalise_layout(item) for item in layouts) if layout is not None
    ]
    atomic_write_json(
        path,
        {"layouts": normalised},
        prefix=".live-monitoring-layouts-",
    )


def next_custom_name(layouts: list[dict[str, Any]] | None = None) -> str:
    """Return the next unsaved layout name in the Custom N sequence."""
    max_seen = 0
    for layout in layouts if layouts is not None else load_layouts():
        match = _CUSTOM_RE.match(str(layout.get("name") or ""))
        if match is not None:
            max_seen = max(max_seen, int(match.group("number")))
    return f"Custom {max_seen + 1}"


def save_new_layout(
    *,
    name: str,
    size: str,
    order: list[int],
    visible: list[int],
    fallback_name: str | None = None,
) -> dict[str, Any]:
    """Create and persist a new custom Live Monitoring layout."""
    layouts = load_layouts()
    layout = {
        "id": uuid.uuid4().hex,
        "name": clean_name(name, fallback_name or next_custom_name(layouts)),
        "size": size if size in _VALID_SIZES else DEFAULT_LAYOUT_SIZE,
        "order": _normalise_ids(order),
        "visible": _normalise_ids(visible),
    }
    layouts.append(layout)
    save_layouts(layouts)
    return layout


def update_layout(
    layout_id: str,
    *,
    name: str | None = None,
    size: str | None = None,
    order: list[int] | None = None,
    visible: list[int] | None = None,
) -> dict[str, Any] | None:
    """Update an existing layout and return it."""
    layouts = load_layouts()
    updated: dict[str, Any] | None = None
    for layout in layouts:
        if layout.get("id") != layout_id:
            continue
        if name is not None:
            layout["name"] = clean_name(name, str(layout.get("name") or "Custom"))
        if size is not None:
            layout["size"] = size if size in _VALID_SIZES else DEFAULT_LAYOUT_SIZE
        if order is not None:
            layout["order"] = _normalise_ids(order)
        if visible is not None:
            layout["visible"] = _normalise_ids(visible)
        updated = layout
        break

    if updated is not None:
        save_layouts(layouts)
    return updated


def delete_layout(layout_id: str) -> bool:
    """Delete a saved custom layout by id."""
    layouts = load_layouts()
    kept = [layout for layout in layouts if layout.get("id") != layout_id]
    if len(kept) == len(layouts):
        return False
    save_layouts(kept)
    return True
