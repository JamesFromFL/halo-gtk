"""Devices cache rendering and visible-only Chime lifecycle."""

import os
from types import SimpleNamespace

import pytest

from halo_gtk import devices_page as page_module
from halo_gtk.chime import ChimeAccountSnapshot
from halo_gtk.device_index import device_index
from halo_gtk.devices_page import DevicesPage
from tests import test_chime_details as detail_tests
from tests.test_chime_details import Client, Widget, account, device

harness = detail_tests.harness


class PageHarness:
    def __init__(self, context):
        self._visible = False
        self._index_owner = None
        self._device_search = SimpleNamespace(set_text=lambda _: None)
        self._apply_inventory_filter = lambda: None
        self._dialog = None
        self._chime_rows = []
        self._account_group = Widget()
        self._summary_row = Widget()
        self._device_count_label = Widget()
        self._camera_row = Widget()
        self._chime_group = Widget()
        self._refresh_button = Widget()
        self._chime_message = Widget()
        self._session = page_module._ChimeViewSession(
            self._snapshot_changed, self._account_retired, provider=lambda: context.current[0]
        )


for name in (
    "_update_index",
    "refresh",
    "on_page_shown",
    "on_page_hidden",
    "_account_retired",
    "_close_dialog",
    "_fetch",
    "_snapshot_changed",
    "_render_chimes",
    "_open_chime",
    "_dialog_closed",
):
    setattr(PageHarness, name, getattr(DevicesPage, name))


@pytest.fixture
def page(harness, monkeypatch):
    monkeypatch.setattr(page_module, "get_client", lambda: harness.current[0])
    monkeypatch.setattr(page_module.Adw, "ActionRow", Widget)
    monkeypatch.setattr(page_module.Gtk, "Image", Widget)
    return PageHarness(harness)


def test_hidden_refresh_is_cache_only_and_does_not_bind(page, harness):
    for _ in range(10):
        page.refresh()
    assert not harness.client.calls
    assert not harness.client.callbacks
    assert not harness.scheduler.sources
    assert len(page._chime_rows) == 1


def test_shown_is_idempotent_and_hide_cancels_read_consumer(page, harness):
    page.on_page_shown()
    page.on_page_shown()
    assert harness.client.calls == [("inventory", (), {"force": False})]
    assert len(harness.client.callbacks) == 1
    read = harness.client.futures[-1]
    page.on_page_hidden()
    assert read.cancelled()
    assert not harness.client.callbacks
    assert not harness.scheduler.sources


def test_counts_replace_sdk_chimes_without_altering_other_families():
    sdk = [
        SimpleNamespace(family=family) for family in ("doorbots", "chimes", "chimes", "intercoms")
    ]
    assert device_index(sdk, account(device())).counts() == (
        3,
        1,
        ["chimes", "doorbots", "intercoms"],
    )
    empty = ChimeAccountSnapshot(3, complete=True)
    assert device_index(sdk, empty).counts() == (2, 1, ["doorbots", "intercoms"])
    assert device_index(sdk, ChimeAccountSnapshot(3)).counts() == (
        4,
        1,
        ["chimes", "doorbots", "intercoms"],
    )


def test_valid_empty_then_failed_read_does_not_revive_removed_sdk_chimes():
    sdk = [SimpleNamespace(family="chimes"), SimpleNamespace(family="doorbots")]
    from halo_gtk.chime import ChimeReadStatus

    failed_after_empty = ChimeAccountSnapshot(
        3, complete=False, devices=(), has_inventory=True, status=ChimeReadStatus.STALE
    )
    assert device_index(sdk, failed_after_empty).counts() == (1, 1, ["doorbots"])


def test_unknown_model_remains_activatable_literal_read_only_row(page, harness):
    harness.client.snapshot = account(
        device(
            kind="future_chime",
            name="<b>Private</b>",
            can_write=False,
            unavailable_reason="unsupported-model",
        )
    )
    page.refresh()
    row = page._chime_rows[0]
    assert row.title == "<b>Private</b>" and row.use_markup is False
    assert row.activatable and "Read only" in row.subtitle
    assert not harness.client.calls


def test_explicit_empty_is_distinct_from_unloaded_inventory(page, harness):
    harness.client.snapshot = ChimeAccountSnapshot(3, complete=True)
    page.refresh()
    assert page._chime_rows[0].title == "No Chimes reported"
    harness.client.snapshot = ChimeAccountSnapshot(3)
    page.refresh()
    assert page._chime_rows[0].title == "Chime inventory not loaded"


def test_hidden_refresh_retires_changed_account_and_dialog_without_network(page, harness):
    page.on_page_shown()
    retired = []
    page._dialog = SimpleNamespace(retire=lambda: retired.append(True))
    harness.current[0] = Client(account(device(name="New account"), generation=4))
    page.refresh()
    assert retired == [True] and page._dialog is None
    assert harness.client.futures[0].cancelled()
    assert not harness.current[0].calls
    assert page._chime_rows[0].title == "New account"


def test_stale_row_activation_cannot_open_reused_id(page, harness, monkeypatch):
    page.on_page_shown()
    harness.client.snapshot = account(device(identity_epoch=3))
    monkeypatch.setattr(
        page_module, "ChimeDetails", lambda *args: pytest.fail("old identity opened")
    )
    page._open_chime(None, 42, 2, 3)


def test_hide_clears_rows_and_closes_parented_dialog(page, harness):
    page.on_page_shown()
    retired = []
    page._dialog = SimpleNamespace(retire=lambda: retired.append(True))
    page.on_page_hidden()
    assert retired == [True]
    assert page._chime_rows[0].title == "Chime inventory not loaded"


def test_late_old_snapshot_callback_reads_only_current_cache(page, harness):
    page.on_page_shown()
    old = harness.client.snapshot
    harness.client.snapshot = account(device(name="Newest"))
    page._session._on_snapshot(old)
    harness.scheduler.drain()
    assert page._chime_rows[0].title == "Newest"


def test_refresh_failure_shows_safe_error_and_releases_button(page, harness):
    page.on_page_shown()
    harness.client.futures[0].set_exception(RuntimeError("owner=private&token=SECRET"))
    harness.scheduler.drain()
    assert page._refresh_button.sensitive
    assert "unavailable" in page._chime_message.label
    assert "SECRET" not in page._chime_message.label


def _filter_page(monkeypatch, query="", family="all"):
    from tests.test_intercom_details import device as intercom_device
    from tests.test_intercom_details import snapshot as intercom_snapshot
    from tests.test_light_group_details import snapshot as lighting

    monkeypatch.setattr(page_module.Adw, "ActionRow", Widget)
    monkeypatch.setattr(page_module.Gtk, "Image", Widget)
    page = SimpleNamespace(
        _selected_family=family,
        _device_search=SimpleNamespace(get_text=lambda: query),
        _account_group=Widget(),
        _search_empty=Widget(),
        _index=device_index(
            [],
            account(device()),
            intercom_snapshot(intercom_device(connection="offline")),
            lighting=lighting(),
        ),
        _result_limit=40,
        _shown_results=(),
        _result_rows=[],
        _results=Widget(),
        _more_results=Widget(),
        _open_result=lambda *_: None,
    )
    page._results.set_title = lambda title: setattr(page._results, "title", title)
    page._device_sections = tuple(
        (key, Widget(), Widget()) for key in ("chimes", "lighting", "intercoms")
    )
    return page


def test_device_search_filters_cached_status_and_names_without_a_client(monkeypatch):
    page = _filter_page(monkeypatch, "  OFFLINE  ")
    DevicesPage._apply_inventory_filter(page)
    assert len(page._result_rows) == 1 and "Entrance" in page._result_rows[0].title
    assert not page._search_empty.visible
    assert not any(group.visible for _, group, _ in page._device_sections)


def test_device_category_keeps_empty_section_refresh_available(monkeypatch):
    page = _filter_page(monkeypatch, family="lighting")
    DevicesPage._apply_inventory_filter(page)
    assert [group.visible for _, group, _ in page._device_sections] == [False, True, False]
    assert not page._search_empty.visible


def test_device_search_respects_selected_family_and_reports_no_matches(monkeypatch):
    page = _filter_page(monkeypatch, "entrance", "chimes")
    DevicesPage._apply_inventory_filter(page)
    assert page._search_empty.visible
    assert not any(group.visible for _, group, _ in page._device_sections)


def test_index_covers_all_locations_and_deduplicates_beams(monkeypatch):
    from halo_gtk.alarm.beams import BeamsLight, BeamsSnapshot
    from halo_gtk.alarm.models import (
        AlarmAccountSnapshot,
        AlarmAssetSnapshot,
        AlarmDeviceKind,
        AlarmDeviceSnapshot,
        AlarmLocationSnapshot,
        TriState,
    )
    from tests.test_intercom_details import device as intercom_device
    from tests.test_intercom_details import snapshot as intercom_snapshot
    from tests.test_light_group_details import group, location
    from tests.test_light_group_details import snapshot as lighting_snapshot

    def sensor(location_id):
        return AlarmDeviceSnapshot(
            location_id,
            "asset",
            "sensor",
            name="Door",
            room="Hall",
            kind=AlarmDeviceKind.CONTACT_SENSOR,
            contact=TriState.ACTIVE,
            epoch=5,
        )

    light = AlarmDeviceSnapshot("home", "asset", "lamp", name="Porch")
    locations = tuple(
        AlarmLocationSnapshot(
            location_id,
            name=name,
            assets=(AlarmAssetSnapshot(location_id, "asset", devices=devices),),
        )
        for location_id, name, devices in (
            ("home", "Home", (sensor("home"), light)),
            ("work", "Office", (sensor("work"),)),
        )
    )
    alarm = AlarmAccountSnapshot(generation=7, locations=locations)
    beams = BeamsSnapshot(7, (BeamsLight(light, "Home", None, TriState.ACTIVE, 1, 2),))
    lighting = lighting_snapshot(
        location(name="Home"),
        location(group(location_id="yard"), location_id="yard", name="Garden"),
    )
    camera = SimpleNamespace(
        id=42, location_id="home", family="stickup_cams", model="Floodlight", name="Camera"
    )
    monkeypatch.setattr("halo_gtk.device_index.device_names.display_name", lambda _: "Garden view")
    index = device_index(
        [
            camera,
            SimpleNamespace(family="chimes"),
            SimpleNamespace(family="other", kind="intercom_handset_audio"),
        ],
        account(device(location_id="home")),
        intercom_snapshot(intercom_device()),
        alarm=alarm,
        beams=beams,
        lighting=lighting,
    )
    assert index.counts() == (6, 1, ["beams", "chimes", "intercoms", "security", "stickup_cams"])
    assert len(index.entries) == 8
    assert len(list(index.search("hall door", "security"))) == 2
    (camera_entry,) = index.search("floodlight Garden", "cameras")
    (sensor_entry,) = index.search("Office Open")
    assert sensor_entry.target == ("work", "asset", "sensor", 5, 7)
    assert len(list(index.search("Porch"))) == 1
    assert next(index.search("Home Chime")).family == "chimes"
    assert next(index.search("intercom audio")).family == "intercoms"
    assert next(index.search("Garden lights", "lighting")).target == (5, "yard", 3, "lights", 2)
    assert next(index.search("porch", "lighting")).family == "beams"

    opened = []
    client = SimpleNamespace(
        is_authenticated=True, get_alarm_snapshot=lambda: alarm, get_device_by_id=lambda _: camera
    )
    monkeypatch.setattr(page_module, "get_client", lambda: client)
    row = object()
    page = SimpleNamespace(
        _index_owner=client,
        _result_rows=[row],
        _visible=True,
        _on_open_camera=opened.append,
        _on_open_security=lambda loc, **kw: opened.append((loc, kw)),
    )
    DevicesPage._open_result(page, row, camera_entry)
    DevicesPage._open_result(page, row, sensor_entry)
    # A reused device ID or location in a different generation cannot be followed.
    client.get_device_by_id = lambda _: SimpleNamespace(id=42)
    client.get_alarm_snapshot = lambda: AlarmAccountSnapshot(generation=8, locations=locations)
    DevicesPage._open_result(page, row, camera_entry)
    DevicesPage._open_result(page, row, sensor_entry)
    assert opened == [42, ("work", {"asset_id": "asset", "zid": "sensor"})]


def test_chime_row_survives_updates_but_not_identity_changes(page):
    page._render_chimes(account(device()))
    original = page._chime_rows[0]
    page._render_chimes(account(device(name="Renamed", can_write=False)))
    assert page._chime_rows == [original]
    assert original.title == "Renamed" and "Read only" in original.subtitle
    assert len(original.signals) == 1
    page._render_chimes(account(device(identity_epoch=3)))
    assert original not in page._chime_rows and original not in page._chime_group.children


def test_beams_status_refresh_reuses_current_light_row(page):
    from halo_gtk.alarm.models import TriState

    page._beams_session = page._session
    page._beams_group = Widget()
    page._beams_refresh = Widget()
    page._beams_message = Widget()
    page._beams_rows = []
    page._open_beams = lambda *_: None
    light = SimpleNamespace(
        identity=("location", "asset", "light"),
        device=SimpleNamespace(epoch=5, name="Lamp"),
        location_name="Entry",
        reported_on=TriState.ACTIVE,
        reason=None,
    )
    snapshot = SimpleNamespace(generation=1, lights=(light,), truncated=False)
    DevicesPage._render_beams(page, snapshot)
    row = page._beams_rows[0]
    light.reported_on = TriState.INACTIVE
    DevicesPage._render_beams(page, snapshot)
    assert page._beams_rows == [row] and "Reported Off" in row.subtitle


@pytest.mark.skipif(
    os.environ.get("HALO_NATIVE_LAYOUT_TESTS") != "1", reason="Requires isolated GTK display"
)
def test_native_inventory_refresh_keeps_focused_row():
    from gi.repository import Adw, Gtk

    from tests.test_keypad_native import settle

    Adw.init()
    window = Adw.Window()
    group = Adw.PreferencesGroup()
    page = SimpleNamespace(
        _visible=False,
        _chime_group=group,
        _chime_rows=[],
        _open_chime=lambda *_: None,
        _refresh_button=Gtk.Button(),
        _chime_message=Gtk.Label(),
    )
    try:
        window.set_content(group)
        DevicesPage._render_chimes(page, account(device()))
        window.present()
        settle()
        row = page._chime_rows[0]
        assert row.grab_focus()
        DevicesPage._render_chimes(page, account(device(name="Renamed")))
        settle()
        assert window.get_focus() is row and row.get_title() == "Renamed"
    finally:
        window.destroy()
