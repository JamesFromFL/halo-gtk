"""Exercise the actual SDK indexing and permission receipt together."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ring_doorbell import Ring

from halo_gtk.ring_client import RingClient, _install_device_inventory_refresh


def camera(denied):
    return dict(
        id=22, kind="doorbell_v3", description="Test", settings={"live_view_disabled": denied}
    )


def adapter():
    client = RingClient()
    ring = client._ring = Ring(None)
    _install_device_inventory_refresh(ring)

    async def observe(inventory):
        ring.async_query = AsyncMock(return_value=SimpleNamespace(json=lambda: inventory))
        await ring.async_update_devices()
        client._record_camera_privacy_receipt()
        return ring.devices().all_devices

    return client.camera_privacy, observe


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("family", ["doorbots", "authorized_doorbots", "stickup_cams"])
async def test_no_grant_for_conflicting_inventory(first, family):
    privacy, observe = adapter()
    (device,) = await observe({"doorbots": [camera(False)]})
    previous = privacy.acquire(device, "live")
    assert previous
    rows = {"doorbots": [camera(first)]}
    rows.setdefault(family, []).append(camera(not first))
    await observe(rows)
    assert not privacy.valid(previous)
    assert privacy.acquire_for_id(22, "live") is None


@pytest.mark.asyncio
async def test_malformed_unrelated_device_cannot_withhold_denial():
    privacy, observe = adapter()
    (device,) = await observe({"doorbots": [camera(False)]})
    previous = privacy.acquire(device, "live")
    assert previous
    await observe(
        {"doorbots": [camera(True)], "chimes": [{"kind": "chime_v2"}, None], "other": True}
    )
    assert not privacy.valid(previous)
    assert privacy.view(device).reason == "live_disabled"
