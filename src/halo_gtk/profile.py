"""Separate local device preferences by the active Ring account."""

from pathlib import Path


def active_profile() -> str | None:
    from halo_gtk.ring_client import get_client
    from halo_gtk.secret_store import valid_history_profile

    client = get_client()
    if client is None:
        return None
    key = getattr(client, "_history_profile", None)
    if valid_history_profile(key):
        return key
    # Never let an unbound session pick up another account's device settings.
    return "unbound"


def device_file(path: Path, *, writing=False) -> Path:
    key = active_profile()
    if writing and key == "unbound":
        raise ValueError("Sign in again to bind device preferences to this account.")
    return path if key is None else path.parent / "profiles" / key / path.name
