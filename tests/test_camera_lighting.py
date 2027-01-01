"""Camera light evidence, acknowledgement fences and send-once outcomes."""

from types import SimpleNamespace

import pytest

from halo_gtk.camera_lighting import (
    CameraLightingView,
    camera_lighting_receipt,
    receipt_row,
)
from halo_gtk.camera_privacy import privacy_time
from halo_gtk.lighting_actions import LightingActionError
from halo_gtk.ring_json import RingJsonError, RingWriteReceipt
from tests.test_lighting_actions import fixture, observe


def camera(status="on", settings=None, **kwargs):
    return SimpleNamespace(
        id=1,
        family="stickup_cams",
        _attrs={"led_status": status, "settings": settings or {}},
        **kwargs,
    )


def row(device):
    return camera_lighting_receipt([device], received_at=100, revision=0).rows[0]


@pytest.mark.parametrize("value", [True, False, 0, 1, None, "ON", " off ", "active", {}, []])
def test_status_requires_exact_on_or_off(value):
    assert row(camera(value)).light is None


@pytest.mark.parametrize("value,expected", [("on", True), ("off", False)])
def test_exact_led_status_is_copied_without_sdk_defaults(value, expected):
    device = camera(value, light=not expected)
    receipt = camera_lighting_receipt([device], received_at=100, revision=0)
    device._attrs["led_status"] = "off" if expected else "on"
    assert receipt.rows[0].light is expected


@pytest.mark.parametrize("duration", [False, True, None, 0, 29, 901, 60.0, "60", -1])
def test_motion_duration_rejects_coercion_and_indefinite_values(duration):
    assert (
        row(
            camera(settings={"floodlight_settings": {"duration": duration}})
        ).motion_duration_seconds
        is None
    )


@pytest.mark.parametrize("duration", [30, 60, 900])
def test_native_motion_duration_is_read_only_and_bounded(duration):
    settings = {
        "floodlight_settings": {
            "duration": duration,
            "always_on": True,
            "always_on_duration": 0,
            "always_on_duration_secs": 0,
        }
    }
    assert row(camera(settings=settings)).motion_duration_seconds == duration


@pytest.mark.parametrize("alternate", [None, [], {"duration": 90}, {"duration": "60"}])
def test_duplicate_timer_surface_conflict_is_unknown(alternate):
    settings = {"floodlight_settings": {"duration": 60}, "light_settings": alternate}
    assert row(camera(settings=settings)).motion_duration_seconds is None


def test_alternate_timer_cannot_rescue_absent_primary():
    assert (
        row(camera(settings={"light_settings": {"duration": 60}})).motion_duration_seconds is None
    )


def test_duplicate_camera_id_is_not_an_arbitrary_observation():
    receipt = camera_lighting_receipt([camera(), camera("off")], received_at=100, revision=0)
    assert receipt.rows == ()


def test_receipt_expiry_identity_and_revision_are_independent_fences():
    device = camera()
    receipt = camera_lighting_receipt([device], received_at=100, revision=2)
    assert receipt_row(receipt, device, 2, now=190).light is True
    assert receipt_row(receipt, device, 2, now=191) is None
    assert receipt_row(receipt, camera(), 2, now=101) is None
    assert receipt_row(receipt, device, 3, now=101) is None
    assert receipt_row(receipt, device, 2, now=99) is None


def test_send_and_ack_are_idempotent_and_old_token_cannot_mutate_revision():
    _, device, actions, _ = fixture()
    assert actions.view(device).light is False
    token = actions.try_acquire()
    assert actions.revision == 0
    assert actions.mark_sent(token, camera=device) and actions.mark_sent(token, camera=device)
    assert actions.revision == 1 and actions.view(device).light is None
    during = camera_lighting_receipt([device], received_at=privacy_time(), revision=1)
    assert actions.acknowledge(token) == actions.acknowledge(token) == 2
    actions.observe(during)
    assert actions.view(device).light is None
    actions.release(token)
    current = actions.try_acquire()
    assert not actions.mark_sent(token) and actions.acknowledge(token) is None
    assert actions.revision == 2
    actions.release(current)


@pytest.mark.asyncio
async def test_accepted_then_observed_requires_get_started_after_acknowledgement():
    client, device, actions, calls = fixture()
    original = client._transport.request_write
    phases = []

    async def write(*args, **kwargs):
        phases.append(actions.view(device).phase)
        result = await original(*args, **kwargs)
        # A successful inventory GET during the PUT is still insufficient.
        observe(actions, [device])
        assert actions.revision == 1
        return result

    async def read(*args):
        phases.append(actions.view(device).phase)
        assert actions.revision == 2
        assert actions.view(device).light is None
        device._attrs["led_status"] = "on"
        observe(actions, [device])

    client._transport.request_write = write
    client._async_refresh_devices = read
    result = await actions.camera_light(device, True)
    assert phases == ["pending", "accepted"]
    assert result.phase == "observed" and result.light is True and result.accepted
    assert calls == [True] and actions._active is None
    await actions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_accepted_write_with_missing_or_different_readback_stays_uncertain(failure):
    client, device, actions, calls = fixture()

    async def read(*_):
        if failure:
            raise RuntimeError("synthetic read failed")
        observe(actions, [device])  # Still Off.

    client._async_refresh_devices = read
    result = await actions.camera_light(device, True)
    assert result.phase == "uncertain" and result.accepted
    assert result.light is (None if failure else False)
    assert "accepted On" in result.message and "unconfirmed" in result.message
    assert calls == [True] and not result.button_active and result.needs_choice
    device._attrs["led_status"] = "on"
    observe(actions, [device])
    assert actions.view(device).phase == "observed"
    await actions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [True, False])
async def test_manual_or_motion_changes_after_confirmation_replace_completed_request(requested):
    _, device, actions, calls = fixture()
    assert (await actions.camera_light(device, requested)).phase == "observed"
    device._attrs["led_status"] = "off" if requested else "on"
    for _ in range(3):
        observe(actions, [device])
        view = actions.view(device)
        assert view.phase == "observed" and view.requested is None
        assert view.button_active is not requested and not view.needs_choice
    assert calls == [requested]
    await actions.close()


@pytest.mark.asyncio
async def test_unrelated_lighting_mutations_preserve_camera_and_timer():
    _, device, actions, _ = fixture()
    await actions.camera_light(device, True)
    member = SimpleNamespace(api_id="12", kind="stickup_cam", location_id="elsewhere")
    for members in (None, [member]):
        token = actions.try_acquire()
        assert actions.mark_sent(token)
        if members:
            actions.invalidate_group_members("elsewhere", members)
        assert actions.acknowledge(token) is not None
        actions.release(token)
        view = actions.view(device)
        assert view.light is True and view.motion_duration_seconds == 60
    await actions.close()


@pytest.mark.parametrize("surface", ["grid", "focused"])
@pytest.mark.parametrize("selection", ["cancel", "off", "on", "retired"])
def test_unknown_state_requires_explicit_current_choice(monkeypatch, surface, selection):
    from halo_gtk import cameras_page, focused_live_page

    client, device, actions, _ = fixture()
    device.name = "Garden"
    device._attrs.pop("led_status")
    observe(actions, [device])
    current = [client]
    monkeypatch.setattr(cameras_page, "get_client", lambda: current[0])
    monkeypatch.setattr(focused_live_page, "_ring_client", lambda: current[0])
    callbacks, commands = [], []
    dialog = SimpleNamespace(
        add_response=lambda *_: None,
        set_default_response=lambda *_: None,
        set_close_response=lambda *_: None,
        connect=lambda _, callback: callbacks.append(callback),
        present=lambda *_: None,
    )
    monkeypatch.setattr(cameras_page.Adw, "AlertDialog", lambda **_: dialog)
    if surface == "grid":
        page = cameras_page.CamerasPage.__new__(cameras_page.CamerasPage)
        page._cards = {12: SimpleNamespace(device=device, _refresh_lighting=lambda: None)}
        page._send_tile_light_command = lambda *args: commands.append(args[-1])
        page._on_tile_light_toggle(device, True)
    else:
        page = focused_live_page.FocusedLivePage.__new__(focused_live_page.FocusedLivePage)
        page._device = device
        page._view_generation = 1
        page._refresh_lighting = page._refresh_light_icon = lambda: None
        page._send_light_command = lambda *args: commands.append(args[-1])
        page._on_light_toggled(SimpleNamespace(get_active=lambda: True))
    assert not commands
    if selection == "retired":
        current.clear()
        current.append(object())
    callbacks[0](dialog, "on" if selection == "retired" else selection)
    assert commands == ([] if selection in {"cancel", "retired"} else [selection == "on"])


@pytest.mark.asyncio
async def test_presend_auth_failure_has_no_mutation_or_readback():
    client, device, actions, calls = fixture()

    async def blocked(*_, **__):
        raise RingJsonError("authentication-failed")

    client._transport.request_write = blocked
    client._async_refresh_devices = lambda *_: pytest.fail("No GET after rejected preflight")
    with pytest.raises(LightingActionError) as caught:
        await actions.camera_light(device, True)
    assert not caught.value.possibly_sent and actions.revision == 0 and calls == []
    assert actions.view(device).phase == "rejected"
    await actions.close()


@pytest.mark.asyncio
async def test_partial_accepted_body_is_not_retried_and_can_be_observed():
    client, device, actions, calls = fixture()
    original = client._transport.request_write

    async def write(*args, **kwargs):
        await original(*args, **kwargs)
        return RingWriteReceipt(202, body_complete=False, body_error="body-timeout")

    client._transport.request_write = write
    result = await actions.camera_light(device, True)
    assert result.phase == "observed" and calls == [True]
    await actions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", [None, True, 0, -1, "../x", "1?on=off", "1/2", "1%2f2"])
async def test_invalid_api_id_never_enters_transport(identifier):
    client, device, actions, calls = fixture()
    device.device_api_id = identifier
    with pytest.raises(LightingActionError):
        await actions.camera_light(device, True)
    assert calls == [] and not actions._tasks
    await actions.close()


def test_unknown_presentation_does_not_claim_off_or_hold_support():
    view = CameraLightingView()
    assert "unknown" in view.message and "Off" not in view.message
    assert "hold" not in view.message


@pytest.mark.asyncio
async def test_cancellation_before_owned_task_starts_cannot_leave_pending(monkeypatch):
    import asyncio

    from halo_gtk import lighting_actions

    client, device, actions, calls = fixture()
    create = asyncio.create_task

    def cancelled(coroutine):
        task = create(coroutine)
        task.cancel()
        return task

    monkeypatch.setattr(lighting_actions.asyncio, "create_task", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await actions.camera_light(device, True)
    await asyncio.sleep(0)
    assert actions.view(device).phase == "rejected"
    assert calls == [] and actions._active is None and not actions._tasks
    monkeypatch.setattr(lighting_actions.asyncio, "create_task", create)
    await actions.close()


@pytest.mark.asyncio
async def test_delayed_lamp_report_reconciles_without_resending(monkeypatch):
    import asyncio

    client, device, actions, calls = fixture()

    async def delay(seconds):
        if seconds >= 1:
            device._attrs["led_status"] = "on"

    async def read(*_):
        observe(actions, [device])

    monkeypatch.setattr(asyncio, "sleep", delay)
    client._async_refresh_devices = read
    assert (await actions.camera_light(device, True)).phase == "observed"
    assert calls == [True]
    await actions.close()
