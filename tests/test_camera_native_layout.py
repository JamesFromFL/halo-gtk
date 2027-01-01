"""Native layout regressions; opt in on an isolated GTK display.

Run with HALO_NATIVE_LAYOUT_TESTS=1 and an isolated GDK_BACKEND/BROADWAY_DISPLAY.
These checks construct a signed-out window and never create a Ring client.
"""

import io
import os
from gettext import gettext
from types import SimpleNamespace

import gi
import pytest
from PIL import Image

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")

from gi.repository import Adw, GdkPixbuf, GLib, Gst, Gtk  # noqa: E402

from halo_gtk import config, ring_client  # noqa: E402
from halo_gtk.camera_privacy import CameraPreview  # noqa: E402
from halo_gtk.cameras_page import CamerasPage, CameraTile  # noqa: E402
from halo_gtk.ring_client import get_client  # noqa: E402
from halo_gtk.window import RingWindow  # noqa: E402
from tests.privacy_helpers import grant  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("HALO_NATIVE_LAYOUT_TESTS") != "1",
    reason="Requires an explicitly enabled, isolated GTK display",
)


@pytest.fixture
def isolated_native_ui(monkeypatch):
    Adw.init()
    Gst.init(None)
    assert get_client() is None
    monkeypatch.setattr(config, "load", lambda: config.defaults())
    monkeypatch.setattr(config, "save", lambda *_: None)
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)


def _settle():
    loop = GLib.MainLoop()
    GLib.timeout_add(50, lambda: (loop.quit(), GLib.SOURCE_REMOVE)[1])
    loop.run()


@pytest.mark.parametrize("width", [1440, 1050, 420])
def test_camera_inspector_adapts_before_content_allocation(isolated_native_ui, width):
    window = RingWindow()
    try:
        logo = window._brand.get_first_child()
        assert isinstance(logo, Gtk.Picture)
        assert logo.get_paintable() is not None
        window.set_default_size(width, 920)
        window._show_page("cameras")
        window.present()
        for _ in range(3):
            window.allocate(width, 920, -1, None)
            window.get_content().allocate(width, 920, -1, None)
            _settle()
        page = window._cameras_page
        inspector = page.inspector_split_view
        assert inspector.get_collapsed() is (width <= 1100)
        assert window._compact is (width <= 980)
        assert page.get_width() == width
        assert page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= width

        # A hidden inspector stays available as an overlay on narrow windows.
        page._inspector_toggle.set_active(True)
        assert inspector.get_show_sidebar()
        assert page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= width
    finally:
        window.stop_runtime_streams()
        window.destroy()
        _settle()
    assert get_client() is None


def test_embedded_signed_out_message_fits_its_minimum_height(isolated_native_ui):
    page = CamerasPage(lambda *_: None, embedded=True)
    page._show_signed_out_state()
    status = page._status_page
    minimum = page.measure(Gtk.Orientation.VERTICAL, 380).minimum
    natural = page.measure(Gtk.Orientation.VERTICAL, 380).natural

    assert minimum == natural
    page.allocate(380, minimum, -1, None)
    for label in (status._title, status._description):
        assert label.get_visible()
        assert (
            label.get_height() >= label.measure(Gtk.Orientation.VERTICAL, label.get_width()).minimum
        )
        assert label.get_height() > 0
    assert not isinstance(page._scroll, Gtk.ScrolledWindow)


def test_window_starts_when_packaged_logo_decoder_fails(isolated_native_ui, monkeypatch, caplog):
    def fail_to_decode(*_args):
        raise GLib.Error("Synthetic image loader failure")

    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file_at_scale", fail_to_decode)
    window = RingWindow()
    try:
        logo = window._brand.get_first_child()
        assert isinstance(logo, Gtk.Image)
        assert logo.get_icon_name() == "camera-video-symbolic"
        assert logo.get_pixel_size() == 28
        window.set_default_size(420, 920)
        window.present()
        for destination in ("cameras", "history", "devices", "alarm", "dashboard"):
            window._show_page(destination)
            _settle()
            assert window._content_stack.get_visible_child_name() == destination
        assert window.get_mapped()
        assert "Packaged app logo unavailable; using a symbolic icon" in caplog.text
    finally:
        window.stop_runtime_streams()
        window.destroy()
        _settle()
    assert get_client() is None


@pytest.mark.parametrize("dpi", [96, 115])
def test_native_compact_header_fits_all_five_views(isolated_native_ui, dpi, monkeypatch):
    settings = Gtk.Settings.get_default()
    old_dpi = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-xft-dpi", dpi * 1024)
    window = RingWindow()
    try:
        window.set_default_size(360, 800)
        window.present()
        client = SimpleNamespace(is_authenticated=True)
        with monkeypatch.context() as patch:
            patch.setattr("halo_gtk.window.get_client", lambda: client)
            window._update_events_banner(ring_client.LISTENER_POLLING)
        assert window._events_status.get_visible()
        assert not window._events_banner.get_revealed()
        for destination in ("dashboard", "cameras", "history", "devices", "alarm"):
            window._show_page(destination)
            window.allocate(360, 800, -1, None)
            _settle()
            assert window._compact
            assert window._content_header.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
        window._events_status.popup()
        _settle()
        assert window._events_message.get_mapped()
        assert window._events_message.get_text() == window._events_status.get_tooltip_text()
        window._update_events_banner(ring_client.LISTENER_POLLING)
        assert not window._events_status.get_visible()
    finally:
        window.stop_runtime_streams()
        window.destroy()
        settings.set_property("gtk-xft-dpi", old_dpi)
        _settle()


def test_native_microphone_hold_release_focus_and_unmap(isolated_native_ui):
    from types import SimpleNamespace

    from gi.repository import Gdk

    from halo_gtk.talk_button import HoldToTalkButton

    outcomes = []
    events = []
    session = SimpleNamespace(
        start_talking=lambda **kwargs: (
            events.append("start"),
            outcomes.append(kwargs["on_state_changed"]),
        ),
        stop_talking=lambda: events.append("stop"),
    )
    button = HoldToTalkButton(lambda: session)
    window = Adw.Window(content=button)
    try:
        window.present()
        _settle()
        assert button._key_pressed(None, Gdk.KEY_space, 0, 0)
        assert button.get_label() == "Starting microphone…"
        outcomes[-1]("active")
        assert button.get_label() == "Transmitting"
        button._key_released(None, Gdk.KEY_space, 0, 0)
        outcomes[-1]("active")
        assert button.get_label() == "Hold to talk"
        button._press()
        button._window_active(SimpleNamespace(is_active=lambda: False), None)
        button._press()
        window.set_visible(False)
        assert events == ["start", "stop"] * 3
        assert button.get_label() == "Hold to talk"
    finally:
        window.destroy()
        _settle()


def test_native_closing_settings_and_main_exits_and_releases_lease(tmp_path):
    import subprocess
    import sys

    from scripts.managed_install import Manager

    manager = Manager(tmp_path / "halo-gtk" / "managed", home=tmp_path)
    name = "-".join(("a" * 12, "b" * 12, "c" * 12))
    (manager.root / "releases" / name).mkdir(mode=0o700, parents=True)
    # The managed launcher passes its shared lock to the actual GTK process
    # through exec. Give this isolated child the same descriptor lifetime.
    child = """
from gi.repository import GLib
from halo_gtk import config
from halo_gtk.app import RingApplication
from halo_gtk.settings_window import SettingsWindow

app = RingApplication()
config.load = lambda: {**config.defaults(), "background_service": False, "show_tray_icon": False}
app._start_session_restore = lambda: None
app.reconcile_autostart = lambda: None
def visit():
    app._on_settings()
    first = next(win for win in app.get_windows() if isinstance(win, SettingsWindow))
    first.close()
    assert first not in app.get_windows()
    app._on_settings()
    second = next(win for win in app.get_windows() if isinstance(win, SettingsWindow))
    assert second is not first
    second.close()
    app.get_main_window().close()
    return False
GLib.timeout_add(150, visit)
raise SystemExit(app.run(["halo-window-test"]))
"""
    with manager.lease(name, shared=True) as fd:
        proc = subprocess.Popen([sys.executable, "-c", child], pass_fds=(fd,))
    try:
        assert proc.wait(timeout=12) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    with manager.lease(name):
        pass


def test_native_zoomed_canvas_supports_discrete_pan(isolated_native_ui):
    from gi.repository import Gdk

    from halo_gtk.zoom_view import ZoomPaintableView

    canvas = ZoomPaintableView()
    surface = Gtk.DrawingArea(content_width=400, content_height=400)
    canvas.set_paintable(Gtk.WidgetPaintable(widget=surface))
    canvas.allocate(200, 200, -1, None)
    surface.allocate(400, 400, -1, None)
    canvas.set_zoom(2)
    assert canvas.get_focusable()
    assert canvas._pan_key(None, Gdk.KEY_Right, 0, 0)
    assert canvas.pan_origin()[0] < 0
    assert canvas._pan_key(None, Gdk.KEY_Left, 0, 0)
    assert canvas.pan_origin() == (0, 0)
    canvas.set_zoom(1)
    assert not canvas.get_focusable()
    assert not canvas._pan_key(None, Gdk.KEY_Right, 0, 0)


def test_camera_native_inventory_keeps_previews_independent_of_live_selection(
    isolated_native_ui,
    monkeypatch,
):
    settings = config.defaults()
    settings["live_monitoring_hidden_camera_ids"] = [1, 3, 5, 6]
    saved = []
    monkeypatch.setattr(config, "load", lambda: settings.copy())
    monkeypatch.setattr(config, "save", saved.append)

    devices = [SimpleNamespace(id=identity, name=f"Camera {identity}") for identity in range(1, 7)]
    client = grant(SimpleNamespace(), *devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    previews = []
    started = []
    png = io.BytesIO()
    Image.new("RGB", (20, 12), "red").save(png, "PNG")

    def load_snapshot(device, *, restart_timer):
        assert restart_timer
        previews.append(device.id)
        lease = client.camera_privacy.acquire(device, "preview")
        page._set_card_snapshot(device.id, CameraPreview(png.getvalue(), lease))

    def start_tile(tile, volume, *, max_streams):
        assert max_streams == 4
        started.append(tile.device.id)
        return True

    monkeypatch.setattr(page, "_queue_snapshot_load", load_snapshot)
    monkeypatch.setattr(CameraTile, "start_live_monitoring", start_tile)
    try:
        page._populate_devices(devices)
        assert list(page._cards) == [1, 2, 3, 4, 5, 6]
        assert previews == [1, 2, 3, 4, 5, 6]
        assert page._current_live_camera_ids() == [2, 4]
        original_tiles = page._cards.copy()
        original_paintables = {
            key: tile.aspect_box._picture.get_paintable() for key, tile in original_tiles.items()
        }
        assert all(original_paintables.values())

        page._live_camera_checks[2].set_active(False)
        page._live_camera_checks[4].set_active(False)
        assert not page._play_btn.get_sensitive()
        assert saved[-1]["live_monitoring_camera_ids"] == []
        assert page._cards == original_tiles

        for device_id in (1, 3, 5, 6):
            page._live_camera_checks[device_id].set_active(True)
        assert page._play_btn.get_sensitive()
        assert not page._live_camera_checks[2].get_sensitive()
        page._live_camera_checks[2].set_active(True)
        assert not page._live_camera_checks[2].get_active()

        page._play_btn.emit("clicked")
        assert started == [1, 3, 5, 6]
        assert previews == [1, 2, 3, 4, 5, 6]
        assert page._cards == original_tiles
        assert all(
            tile.aspect_box._picture.get_paintable() == original_paintables[key]
            for key, tile in page._cards.items()
        )
    finally:
        page._privacy_watch.close()
        page._clear_grid()


@pytest.mark.parametrize("revoke", ["live_view", "expiry", "replacement_account"])
def test_camera_native_motion_disabled_displays_only_a_qualified_blurred_preview(
    isolated_native_ui,
    monkeypatch,
    revoke,
):
    from halo_gtk import camera_privacy, cameras_page

    warm_camera = SimpleNamespace(id=1, name="Cached camera")
    cold_camera = SimpleNamespace(id=2, name="Camera with no preview")
    devices = [warm_camera, cold_camera]
    client = grant(SimpleNamespace(), *devices)
    active_client = client

    def observe(account, observed_devices):
        account.camera_privacy.observe(
            camera_privacy.ring_privacy_receipt(observed_devices, camera_privacy.privacy_time())
        )

    def png(color):
        output = io.BytesIO()
        Image.new("RGB", (20, 12), color).save(output, "PNG")
        return output.getvalue()

    def displayed_pixel(tile):
        texture = tile.aspect_box._picture.get_paintable()
        if texture is None:
            return None
        with Image.open(io.BytesIO(texture.save_to_png_bytes().get_data())) as image:
            return image.convert("RGB").getpixel((0, 0))

    cold_camera._attrs["settings"]["motion_detection_enabled"] = False
    observe(client, devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: active_client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: active_client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_args, **_kwargs: None)
    try:
        page._populate_devices(devices)
        warm_tile, cold_tile = page._cards[1], page._cards[2]
        assert cold_tile._motion_off_label.get_visible()
        assert cold_tile._motion_off_label.get_text() == "Motion Disabled"
        assert displayed_pixel(cold_tile) is None

        lease = client.camera_privacy.acquire(warm_camera, "preview")
        assert lease is not None
        page._set_card_snapshot(
            warm_camera.id,
            CameraPreview(png((230, 30, 10)), lease),
            obscured=png((58, 28, 22)),
        )
        assert displayed_pixel(warm_tile) == (230, 30, 10)
        assert not warm_tile._motion_off_label.get_visible()

        write = client.camera_privacy.begin_change(warm_camera)
        page._refresh_camera_privacy()
        assert displayed_pixel(warm_tile) is None
        assert not warm_tile._motion_off_label.get_visible()
        warm_camera._attrs["settings"]["motion_detection_enabled"] = False
        client.camera_privacy.end_change(write)
        page._refresh_camera_privacy()
        assert displayed_pixel(warm_tile) is None
        assert not warm_tile._motion_off_label.get_visible()

        observe(client, devices)
        page._refresh_camera_privacy()
        assert displayed_pixel(warm_tile) == (58, 28, 22)
        assert warm_tile._motion_off_label.get_visible()
        assert warm_tile._motion_off_label.get_text() == "Motion Disabled"
        assert not warm_tile._timer_label.get_visible()

        if revoke == "live_view":
            warm_camera._attrs["settings"]["live_view_disabled"] = True
            observe(client, devices)
        elif revoke == "expiry":
            expired_at = camera_privacy.privacy_time() + camera_privacy.PRIVACY_TTL + 1
            monkeypatch.setattr(client.camera_privacy, "_clock", lambda: expired_at)
        else:
            replacement = SimpleNamespace(id=warm_camera.id, name="Other account camera")
            other_client = grant(SimpleNamespace(), replacement)
            replacement._attrs["settings"]["motion_detection_enabled"] = False
            observe(other_client, [replacement])
            active_client = other_client

        page._refresh_camera_privacy()
        assert displayed_pixel(warm_tile) is None
        assert not warm_tile._motion_off_label.get_visible()

        if revoke == "replacement_account":
            page._populate_devices([replacement])
            replacement_tile = page._cards[warm_camera.id]
            assert replacement_tile._motion_off_label.get_visible()
            assert displayed_pixel(replacement_tile) is None
    finally:
        page._privacy_watch.close()
        page._clear_grid()


def test_camera_preview_age_and_description_survive_redisplay(isolated_native_ui, monkeypatch):
    from halo_gtk import camera_privacy

    device = SimpleNamespace(id=1, name="Front camera")
    client = grant(SimpleNamespace(), device)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    # Avoid losing a fraction of a second when the simulated clock crosses
    # a floating-point precision boundary. Keep exact elapsed-time assertions.
    now = 10_000
    monkeypatch.setattr(camera_privacy, "privacy_time", lambda: now)
    page = CamerasPage(lambda *_: None, embedded=True)
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_args, **_kwargs: None)
    try:
        page._populate_devices([device])
        png = io.BytesIO()
        Image.new("RGB", (20, 12), "red").save(png, "PNG")
        lease = client.camera_privacy.acquire(device, "preview")
        page._set_card_snapshot(1, CameraPreview(png.getvalue(), lease, origin="history"))
        assert page._cards[1]._timer_label.get_label() == "0s"
        now += 70.875
        page._cards[1]._update_timer()
        assert page._cards[1]._timer_label.get_label() == "70s"
        now += 0.125
        page._populate_devices([device])
        tile = page._cards[1]
        assert tile._timer_label.get_label() == "71s"
        assert "Earlier Ring event" in tile.aspect_box._picture.get_alternative_text()
        assert "Earlier Ring event" in tile._timer_label.get_tooltip_text()
        now += 23
        tile._update_timer()
        assert tile._timer_label.get_label() == "94s"
    finally:
        page._privacy_watch.close()
        page._clear_grid()


def test_inventory_changes_replace_only_affected_tiles(isolated_native_ui, monkeypatch):
    from halo_gtk import cameras_page

    front = SimpleNamespace(id=1, family="doorbots", name="Front camera")
    rear = SimpleNamespace(id=2, family="stickup_cams", name="Rear camera")
    client = grant(SimpleNamespace(all_devices=[front, rear]), front, rear)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    page._event_client = client
    starts = []
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(page, "_start_selected_monitoring_streams", lambda: starts.append(True))
    try:
        page._populate_devices(client.all_devices)
        old_front, old_rear = page._cards[1], page._cards[2]
        page._active_monitoring_stream_ids = {1, 2}
        page._monitoring_active = True
        lease = client.camera_privacy.acquire(front, "preview")
        page._snapshot_cache[1] = CameraPreview(b"old", lease)
        page._obscured_previews[1] = CameraPreview(b"blurred", lease)
        replacement = SimpleNamespace(id=1, family="doorbots", name="New camera")
        client.all_devices = [replacement, rear]
        grant(client, replacement, rear)
        page._on_camera_receipt()
        assert page._cards[2] is old_rear
        assert page._cards[1] is not old_front
        assert page._cards[1].device is replacement
        assert not page._snapshot_cache and not page._obscured_previews
        assert page._active_monitoring_stream_ids == {2}
        client.all_devices = [rear]
        grant(client, rear)
        page._on_camera_receipt()
        assert page._cards == {2: old_rear}
        assert not starts
    finally:
        page._privacy_watch.close()
        page._clear_grid()


@pytest.mark.parametrize("font", ["Sans 11", "Sans 17"])
def test_primary_routes_and_settings_minimum_width(isolated_native_ui, font):
    from halo_gtk.navigation import DESTINATIONS
    from halo_gtk.settings_window import SettingsWindow

    prefs = Gtk.Settings.get_default()
    old = prefs.get_property("gtk-font-name")
    prefs.set_property("gtk-font-name", font)
    window = RingWindow()
    settings = SettingsWindow()
    failures = []
    try:
        for host in (window, settings):
            host.set_default_size(360, 620)
            host.present()
        _settle()
        for width in (360, 420, 600, 980):
            for host in (window, settings):
                host.allocate(width, 620, -1, None)
            for name in DESTINATIONS:
                assert window.activate_action("win." + name, None)
                _settle()
                assert window._content_stack.get_visible_child_name() == name
                minimum = window._content_stack.measure(Gtk.Orientation.HORIZONTAL, -1).minimum
                if minimum > width:
                    failures.append((name, width, minimum))
            assert window.activate_action("win.back", None)
            assert window._active_page_name == "devices"
            assert window.activate_action("win.search", None)
            page = settings._settings_page
            for name, row in page._rows.items():
                page._on_category_activated(page._category_list, row)
                _settle()
                minimum = page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum
                if minimum > width:
                    failures.append(("settings-" + name, width, minimum))
        assert not failures, failures
    finally:
        window.stop_runtime_streams()
        window.destroy()
        settings.destroy()
        prefs.set_property("gtk-font-name", old)
        _settle()


def test_long_timeline_builds_visible_rows_only(isolated_native_ui, monkeypatch):
    from datetime import UTC, datetime

    window = RingWindow()
    try:
        window.set_default_size(980, 720)
        window.present()
        window._show_page("history")
        page = window._history_page
        _settle()
        created = []
        make_row = page._make_event_row

        def build(event):
            created.append(event["id"])
            return make_row(event)

        monkeypatch.setattr(page, "_make_event_row", build)
        events = [
            dict(id=i, device_id=2, kind="motion", created_at=datetime.now(UTC)) for i in range(750)
        ]
        page._events = events[:700]
        page._history_exhausted = True
        page._fill_event_rows()
        _settle()
        assert 0 < len(created) < 700
        first = page._timeline.select(1)
        changes = []
        page._timeline.store.connect("items-changed", lambda _, *args: changes.append(args))
        page._events.extend(events[700:])
        page._fill_event_rows()
        _settle()
        assert page._timeline.selection.get_selected_item() is first
        assert changes == [(700, 0, 50)]
    finally:
        window.stop_runtime_streams()
        window.destroy()
        _settle()


def test_current_recording_highlight_survives_focus_and_row_recycling(
    isolated_native_ui, monkeypatch
):
    from halo_gtk.history_page import RecordingSelection

    window = RingWindow()
    try:
        window.set_default_size(1360, 880)
        window.present()
        window._show_page("history")
        _settle()
        page = window._history_page
        entries = {}
        opened = []
        make_row = page._make_event_row

        def build(event):
            row = make_row(event)
            entries[event["device_id"]] = row
            return row

        monkeypatch.setattr(page, "_make_event_row", build)
        monkeypatch.setattr(RecordingSelection, "current", lambda _: True)
        monkeypatch.setattr(
            page, "_retry_current_recording", lambda: opened.append(page._current_event)
        )
        # Event IDs are only unique within one camera.
        page._events = [dict(id=1, device_id=i, kind="motion") for i in (10, 20, 30)]
        page._history_exhausted = True
        page._fill_event_rows()
        _settle()
        view = page._event_list
        view.emit("activate", 1)
        page._timeline.selection.set_selected(2)
        assert page._download_btn.grab_focus()
        _settle()
        first = entries[20]
        assert first.get_mapped()
        assert first.has_css_class("halo-current-recording")
        assert first.get_last_child().get_icon_name() == "media-playback-start-symbolic"
        assert not entries[30].has_css_class("halo-current-recording")

        page._events = [dict(event) for event in page._events]
        page._fill_event_rows()
        _settle()
        assert entries[20] is not first
        assert entries[20].has_css_class("halo-current-recording")
        assert len(opened) == 1
        page._on_next_event()
        _settle()
        assert entries[20].get_last_child().get_icon_name() == "go-next-symbolic"
        marked = [
            key for key, row in entries.items() if row.has_css_class("halo-current-recording")
        ]
        assert marked == [30]
        assert len(opened) == 2
        page._reset_current_event()
        assert not entries[30].has_css_class("halo-current-recording")
    finally:
        window.stop_runtime_streams()
        window.destroy()
        _settle()


def test_activity_controls_reflow_and_reflect_recording_source(isolated_native_ui):
    from halo_gtk.history_page import HistoryPage

    settings = Gtk.Settings.get_default()
    previous = settings.get_property("gtk-font-name")
    settings.set_property("gtk-font-name", "Sans 17")
    page = HistoryPage()
    page.split_view.set_collapsed(True)
    try:
        page._update_event_details(
            {"kind": "motion", "_local_video_path": "/fixture/video.mov", "camera_name": "W" * 200}
        )
        assert page._share_btn.get_tooltip_text() == "Copy Local Path"
        assert page._download_btn.get_tooltip_text() == "Show in Folder"
        assert page._share_btn.get_focusable() and page._download_btn.get_focusable()
        page._delete_local_btn.set_visible(True)
        page._history_older_than_by_device = {1: 42}
        page._history_failed_device_ids = {2}
        page._paging_actions.append(page._make_load_older_row())
        for widget in (page, page._alarm_history, page._details_row, page._player):
            assert widget.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
        page._update_event_details({"kind": "motion"})
        assert page._share_btn.get_tooltip_text() == "Copy Recording URL"
        assert page._download_btn.get_tooltip_text() == "Download Recording"
    finally:
        page._player.stop()
        settings.set_property("gtk-font-name", previous)


@pytest.mark.parametrize("font", ["Sans 11", "Sans 17"])
def test_wall_selection_and_play_are_separate_at_minimum_width(
    isolated_native_ui, monkeypatch, font
):
    from gi.repository import Gdk

    prefs = Gtk.Settings.get_default()
    old = prefs.get_property("gtk-font-name")
    prefs.set_property("gtk-font-name", font)
    device = SimpleNamespace(id=42, name="Front Yard " * 30, model="Camera" * 25)
    client = grant(SimpleNamespace(), device)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    opened = []
    page = CamerasPage(lambda *args: opened.append(args[0]), show_monitoring_controls=True)
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_args, **_kwargs: None)
    host = Adw.Window(content=page, default_width=360, default_height=620)
    try:
        page.inspector_split_view.set_collapsed(True)
        page._populate_devices([device])
        page._layout_name.set_label("x" * 50)
        page._rename_layout_btn.set_visible(True)
        page._delete_layout_btn.set_visible(True)
        host.present()
        _settle()
        assert page.measure(Gtk.Orientation.HORIZONTAL, -1).minimum <= 360
        tile = page._cards[42]
        assert tile.get_tooltip_text() == "Show camera controls"
        assert tile._open_btn.get_tooltip_text().startswith("Play ")
        assert "1/4" in page._live_camera_btn.get_label()
        assert page._stop_btn.get_label() == "Stop All"
        tile._on_key_pressed(None, Gdk.KEY_Return, 0, 0)
        assert page.inspector_split_view.get_show_sidebar() and not opened
        page._inspector_toggle.set_active(False)
        tile._open_btn.emit("clicked")
        assert opened == [device]
    finally:
        host.set_content(None)
        host.destroy()
        prefs.set_property("gtk-font-name", old)
        _settle()


def test_sensor_refresh_preserves_other_rows_and_updates_detail_target(
    isolated_native_ui, monkeypatch
):
    from dataclasses import replace

    from halo_gtk.alarm.models import AlarmDeviceSnapshot, TriState
    from halo_gtk.alarm_page import AlarmPage

    page = AlarmPage()
    devices = tuple(
        AlarmDeviceSnapshot("home", "bridge", str(i), f"Sensor {i}") for i in range(350)
    )
    page._rebuild_device_groups(devices)
    rows = page._sensor_rows.copy()
    changed = replace(devices[-1], tamper=TriState.ACTIVE, name="Updated")
    updates = []
    original = page._update_device_row

    def update(row, device):
        original(row, device)
        updates.append(device)

    monkeypatch.setattr(page, "_update_device_row", update)
    page._rebuild_device_groups((*devices[:-1], changed))
    assert updates == [changed]
    assert page._sensor_rows == rows
    opened = []
    monkeypatch.setattr(page, "_present_device_details", opened.append)
    next(row for row in rows.values() if row._device == changed).emit("activated")
    assert opened == [changed]


def test_keyboard_reorder_keeps_the_focused_tile_in_the_grid(isolated_native_ui, monkeypatch):
    from gi.repository import Gdk

    devices = [SimpleNamespace(id=i, name=f"Camera {i}") for i in (1, 2)]
    client = grant(SimpleNamespace(), *devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    window = Adw.Window(content=page)
    try:
        page._populate_devices(devices)
        window.present()
        _settle()
        page._layout_editing = True
        tile = page._cards[2]
        assert tile.grab_focus()
        assert tile._on_key_pressed(None, Gdk.KEY_Left, 0, 0)
        _settle()
        assert page._grid.get_child_at_index(0).get_child() is tile
        assert page._grid.get_child_at_index(1).get_child() is page._cards[1]
        assert tile.get_mapped() and tile.has_focus()
    finally:
        page._privacy_watch.close()
        page._clear_grid()
        window.destroy()


def test_camera_wall_refresh_and_layout_keep_active_tiles(isolated_native_ui, monkeypatch):
    from halo_gtk import cameras_page
    from halo_gtk.view_reads import ReadState

    devices = [SimpleNamespace(id=i, family="doorbots", name=f"Camera {i}") for i in (1, 2)]
    client = grant(SimpleNamespace(all_devices=devices, is_authenticated=True), *devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    page._event_client = client
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    pending = []
    monkeypatch.setattr(page._inventory_reads, "start", lambda _, deliver: pending.append(deliver))
    try:
        page._populate_devices(devices)
        original = page._cards.copy()
        page._monitoring_active = True
        page._active_monitoring_stream_ids = {1, 2}
        page.refresh()
        assert page._cards == original
        pending.pop()(SimpleNamespace(state=ReadState.READY, value=devices))
        assert page._cards == original and page._monitoring_active
        page._live_camera_ids = {2}
        starts = []
        monkeypatch.setattr(page, "_start_selected_monitoring_streams", lambda: starts.append(2))
        page._populate_devices(page._devices)
        assert page._cards[2] is original[2]
        assert page._active_monitoring_stream_ids == {2}
        assert starts == [2]
        page._monitoring_active = True
        page.refresh()
        page.stop_live_monitoring()
        pending.pop()(SimpleNamespace(state=ReadState.READY, value=devices))
        assert not page._monitoring_active and starts == [2]
    finally:
        page._event_client = None
        page._privacy_watch.close()
        page._clear_grid()


@pytest.mark.parametrize("embedded", [False, True])
def test_initial_camera_failure_allows_retry_and_new_receipt(
    isolated_native_ui, monkeypatch, embedded
):
    from halo_gtk import cameras_page
    from halo_gtk.view_reads import ReadResult, ReadState

    front = SimpleNamespace(id=1, family="doorbots", name="Camera")
    client = grant(SimpleNamespace(all_devices=[front], is_authenticated=True), front)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=not embedded, embedded=embedded)
    page._event_client = client
    pending = []
    monkeypatch.setattr(page._inventory_reads, "start", lambda _, deliver: pending.append(deliver))
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    try:
        page.refresh()
        pending.pop()(ReadResult(ReadState.UNAVAILABLE))
        assert page._inventory_retry.get_visible()
        page._on_camera_receipt()
        assert not page._inventory_bound
        page._inventory_retry.emit("clicked")
        assert not page._inventory_retry.get_visible()
        pending.pop()(ReadResult(ReadState.UNAVAILABLE))
        grant(client, front)
        page._on_camera_receipt()
        assert not page._inventory_retry.get_visible()
        assert page._inventory_bound and page._cards[1].device is front
    finally:
        page._event_client = None
        page._privacy_watch.close()
        page._clear_grid()


@pytest.mark.parametrize("action", ["recover", "denied", "stop", "hidden"])
def test_only_active_camera_wall_sessions_resume_muted_after_expiry(
    isolated_native_ui, monkeypatch, action
):
    from halo_gtk import camera_privacy, cameras_page

    cameras = [SimpleNamespace(id=i, family="doorbots", name="Camera") for i in (1, 2)]
    client = grant(
        SimpleNamespace(
            all_devices=cameras, is_authenticated=True, remove_event_callback=lambda _: None
        ),
        *cameras,
    )
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    page._event_client = client
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    starts = []
    try:
        page._populate_devices(cameras)
        page._monitoring_active = True
        page._active_monitoring_stream_ids = {1}
        page._cards[1]._live_active = True
        monkeypatch.setattr(
            CameraTile,
            "start_live_monitoring",
            lambda tile, volume, **kw: starts.append((tile.device.id, volume)),
        )
        client.camera_privacy._received_at -= camera_privacy.PRIVACY_TTL + 1
        page._on_tile_stream_status_changed(cameras[0], "Stream failed")
        page._on_camera_receipt()
        assert not page._cards[1]._live_active and not starts
        assert page._stop_btn.get_sensitive()
        if action == "stop":
            page._on_monitoring_stop()
        if action == "hidden":
            page.deactivate_snapshot_updates()
        if action == "denied":
            cameras[0]._attrs["settings"]["live_view_disabled"] = True
            client.camera_privacy.observe(
                camera_privacy.ring_privacy_receipt(cameras, camera_privacy.privacy_time())
            )
            page._on_camera_receipt()
        grant(client, *cameras)
        page._on_camera_receipt()
        page._on_camera_receipt()
        assert starts == ([(1, 0.0)] if action == "recover" else [])
    finally:
        page._event_client = None
        page._privacy_watch.close()
        page._clear_grid()


def test_overview_uses_saved_wall_positions_and_keeps_legacy_fallback(
    isolated_native_ui, monkeypatch
):
    from halo_gtk import cameras_page

    devices = [SimpleNamespace(id=i, family="doorbots", name=f"Camera {i}") for i in range(1, 6)]
    client = grant(SimpleNamespace(all_devices=devices, is_authenticated=True), *devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    cfg = config.defaults()
    cfg["camera_order"] = [1, 4, 3, 2, 5]
    cfg["live_monitoring_camera_order"] = [5, 3, 2, 1, 4]
    monkeypatch.setattr(config, "load", lambda: cfg)
    page = CamerasPage(lambda *_: None, embedded=True)
    page._event_client = client
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    try:
        page._populate_devices(devices)
        assert list(page._cards) == [5, 3, 2]
        cfg["live_monitoring_camera_order"] = []
        monkeypatch.setattr(page._inventory_reads, "start", lambda *_: None)
        page.refresh()
        page._populate_devices(devices)
        assert list(page._cards) == [1, 4, 3]
    finally:
        page._event_client = None
        page._privacy_watch.close()
        page._clear_grid()


def test_wall_retains_missing_device_positions_and_stops_unmapped_clocks(
    isolated_native_ui, monkeypatch
):
    from halo_gtk import cameras_page

    devices = [SimpleNamespace(id=i, family="doorbots", name=f"Camera {i}") for i in range(1, 4)]
    client = grant(SimpleNamespace(all_devices=devices, is_authenticated=True), *devices)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    cfg = config.defaults()
    cfg["live_monitoring_camera_order"] = [1, 2, 3]
    monkeypatch.setattr(config, "load", lambda: cfg.copy())
    monkeypatch.setattr(config, "save", lambda saved: cfg.update(saved))
    page = CamerasPage(
        lambda *_: None,
        show_monitoring_controls=True,
        camera_order_config_key="live_monitoring_camera_order",
    )
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    window = Gtk.Window(child=page)
    try:
        page._populate_devices([devices[0], devices[2]])
        assert page._order == [1, 2, 3]
        page._on_reorder(3, 1)
        page._save_camera_order()
        assert cfg["live_monitoring_camera_order"] == [3, 2, 1]
        page._populate_devices(devices)
        assert page._order == [3, 2, 1]
        tile = page._cards[2]
        assert tile._timer_source_id is None
        window.present()
        _settle()
        assert tile._timer_source_id is not None
        page.set_visible(False)
        assert tile._timer_source_id is None
    finally:
        page._clear_grid()
        window.destroy()


def test_tile_zero_volume_mutes_and_toggle_restores_previous_level(isolated_native_ui, monkeypatch):
    from halo_gtk import cameras_page

    camera = SimpleNamespace(id=1, family="doorbots", name="Camera")
    client = grant(SimpleNamespace(all_devices=[camera], is_authenticated=True), camera)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(cameras_page, "get_client", lambda: client)
    page = CamerasPage(lambda *_: None, show_monitoring_controls=True)
    monkeypatch.setattr(page, "_queue_snapshot_load", lambda *_a, **_k: None)
    try:
        page._populate_devices([camera])
        tile = page._cards[1]
        tile._volume_scale.set_value(0.65)
        tile._volume_scale.set_value(0)
        assert not tile._volume_btn.get_active()
        assert tile._volume_btn.get_tooltip_text() == "Unmute"
        tile._volume_btn.set_active(True)
        assert tile._volume_scale.get_value() == pytest.approx(0.65)
    finally:
        page._privacy_watch.close()
        page._clear_grid()


def test_native_battery_reminders_yield_to_window_messages(isolated_native_ui):
    window = RingWindow()

    def shown(title):
        def contains(widget):
            if isinstance(widget, Gtk.Label) and widget.get_mapped() and widget.get_text() == title:
                return True
            child = widget.get_first_child()
            while child:
                if contains(child):
                    return True
                child = child.get_next_sibling()
            return False

        _settle()
        return contains(window._toast_overlay)

    try:
        window.present()
        first = window.show_toast("Still watching?", timeout=90, reminder=True)
        assert shown(first.get_title())
        message = window.show_toast("Save cancelled")
        assert shown(message.get_title())
        message.dismiss()
        assert shown(first.get_title())
        second = window.show_toast("Second reminder", timeout=80, reminder=True)
        first.dismiss()
        assert shown(second.get_title())
        warning = window.show_toast("Microphone off")
        assert shown(warning.get_title())
        second.dismiss()
        warning.dismiss()
        regular = window.show_toast("Saved")
        assert regular.get_priority() == Adw.ToastPriority.NORMAL
        assert shown(regular.get_title())
        regular.dismiss()
        window.show_toast("Last reminder", timeout=10, reminder=True)
        window.open_camera_controls("missing")
        assert shown(gettext("Camera unavailable"))
    finally:
        window.stop_runtime_streams()
        window.destroy()
        _settle()


@pytest.mark.parametrize("surface", ["tile", "focused", "recording"])
@pytest.mark.parametrize("action", ["mute", "drag", "quiet-drag"])
def test_native_volume_restores_listening_level(isolated_native_ui, monkeypatch, surface, action):
    from halo_gtk.focused_live_page import FocusedLivePage
    from halo_gtk.recording_player import RecordingPlayer

    if surface == "recording":
        monkeypatch.setattr(RecordingPlayer, "_build_pipeline", lambda *_: None)
        view = RecordingPlayer()
        scale, button = view._vol_scale, view._mute_btn
    else:
        if surface == "tile":
            camera = SimpleNamespace(id=1, name="Camera", family="doorbots")
            view = CameraTile(camera, None, None, None, lambda: False, live_monitoring=True)
        else:
            view = FocusedLivePage()
        scale, button = view._volume_scale, view._volume_btn

    try:
        if action == "mute":
            scale.set_value(0.05)
            button.emit("clicked")
            expected = 0.05
        else:
            scale.set_value(0.8)
            pointers = [
                c
                for c in scale.observe_controllers()
                if isinstance(c, Gtk.GestureClick)
                and c.get_propagation_phase() == Gtk.PropagationPhase.CAPTURE
            ]
            for controller in pointers:
                controller.emit("pressed", 1, 40.0, 4.0)
            for value in (0.6, 0.3, 0.1, 0.05, 0.01, 0):
                scale.set_value(value)
            if action == "quiet-drag":
                scale.set_value(0.05)
                for controller in pointers:
                    controller.emit("released", 1, 5.0, 4.0)
                scale.set_value(0)
                expected = 0.05
            else:
                # GtkRange can claim the sequence after the capture-phase press.
                for controller in pointers:
                    controller.emit("unpaired-release", 0.0, 4.0, 1, None)
                expected = 0.8
        assert button.get_tooltip_text() == "Unmute"
        button.emit("clicked")
        assert scale.get_value() == pytest.approx(expected)
        assert button.get_tooltip_text() == "Mute"
        scale.set_value(0.01)
        scale.set_value(0)
        button.emit("clicked")
        assert scale.get_value() == pytest.approx(0.01)
    finally:
        if surface == "focused":
            view._privacy_watch.close()
