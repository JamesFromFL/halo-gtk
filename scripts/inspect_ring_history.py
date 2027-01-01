#!/usr/bin/env python3
"""Print sanitized recent Ring history fields for event classifier work."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from halo_gtk.ring_client import init_client_from_cache  # noqa: E402

_EVENT_FIELDS = frozenset(
    {
        "kind",
        "type",
        "answered",
        "missed",
        "detection_type",
        "detection_types",
        "cv_properties",
        "person",
        "human",
        "vehicle",
        "motion",
        "package",
        "other_motion",
        "linked",
        "smart_alert",
        "event_type",
    }
)
_EVENT_VALUES = frozenset(
    {
        "ding",
        "motion",
        "human",
        "person",
        "vehicle",
        "package",
        "package_delivery",
        "animal",
        "pet",
        "other_motion",
        "other",
        "unknown",
        "linked",
        "missed",
        "answered",
        "on",
        "off",
        "true",
        "false",
    }
)
_SCALAR_TYPES = (str, int, float, bool, type(None))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect sanitized Ring event history fields for icon/event mapping."
    )
    parser.add_argument("--limit", type=int, default=10, help="events per camera to inspect")
    parser.add_argument(
        "--deep",
        action="store_true",
        help="print sanitized nested interesting fields, not only top-level fields",
    )
    args = parser.parse_args()

    client = init_client_from_cache()
    if client is None or not client.is_authenticated:
        print("No saved Ring session found. Sign in with Halo first, then rerun this script.")
        return 1

    try:
        devices, events = client.event_history(limit=args.limit)
    finally:
        client.stop()

    print(f"Devices with history access: {len(devices)}")
    print(f"Events inspected: {len(events)}")
    print()

    for idx, event in enumerate(events, start=1):
        _print_event(idx, event, deep=args.deep)

    return 0


def _print_event(index: int, event: dict[str, Any], *, deep: bool) -> None:
    print(f"Event {index}")
    print(f"  kind: {_redacted_scalar(event.get('kind'))}")
    print(f"  top_level_keys: {json.dumps(sorted(_safe_keys(event)))}")

    top_level = {
        key: _redacted_scalar(value)
        for key, value in event.items()
        if key in _EVENT_FIELDS and isinstance(value, _SCALAR_TYPES)
    }
    if top_level:
        print("  interesting_top_level:")
        for key in sorted(top_level):
            print(f"    {key}: {top_level[key]}")

    nested_paths = list(_interesting_paths(event)) if deep else []
    if nested_paths:
        print("  interesting_nested:")
        for path, value in nested_paths[:80]:
            print(f"    {path}: {_redacted_scalar(value)}")
        if len(nested_paths) > 80:
            print(f"    ... {len(nested_paths) - 80} more")
    print()


def _interesting_paths(value: Any, *, prefix: str = "", depth: int = 0) -> list[tuple[str, Any]]:
    if depth > 5:
        return []

    found: list[tuple[str, Any]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in _EVENT_FIELDS:
                continue
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(item, _SCALAR_TYPES):
                found.append((path, item))
            elif isinstance(item, dict | list):
                found.extend(_interesting_paths(item, prefix=path, depth=depth + 1))
    elif isinstance(value, list):
        for idx, item in enumerate(value[:20]):
            path = f"{prefix}[{idx}]"
            if isinstance(item, _SCALAR_TYPES):
                found.append((path, item))
            elif isinstance(item, dict | list):
                found.extend(_interesting_paths(item, prefix=path, depth=depth + 1))
    return found


def _safe_keys(event: dict[str, Any]) -> list[str]:
    return [key for key in event if key in _EVENT_FIELDS]


def _redacted_scalar(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return str(value)
    if isinstance(value, str) and value.casefold() in _EVENT_VALUES:
        return value.casefold()
    return "<redacted>"


if __name__ == "__main__":
    raise SystemExit(main())
