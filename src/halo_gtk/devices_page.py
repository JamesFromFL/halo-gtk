"""Unified cached device overview with explicit Chime view lifecycle."""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk, Pango  # noqa: E402

from halo_gtk.beams_details import (  # noqa: E402
    BeamsDetails,
    BeamsViewSession,
    refresh_text,
    reported_text,
)
from halo_gtk.chime_details import (  # noqa: E402
    ChimeDetails,
    _ChimeViewSession,
    _connection_text,
    _write_reason,
)
from halo_gtk.device_index import DeviceIndex, client_device_index  # noqa: E402
from halo_gtk.intercom_details import IntercomDetails, IntercomViewSession  # noqa: E402
from halo_gtk.intercom_details import _fresh as _intercom_fresh  # noqa: E402
from halo_gtk.intercom_details import _retry as _intercom_retry  # noqa: E402
from halo_gtk.light_group_details import (  # noqa: E402
    LightGroupDetails,
    _LightViewSession,
    _report_text,
    _retry_delay,
)
from halo_gtk.ring_client import get_client  # noqa: E402

_FAMILY_LABELS = {
    "doorbots": "Doorbells",
    "authorized_doorbots": "Shared doorbells",
    "stickup_cams": "Cameras",
    "chimes": "Chimes",
    "intercoms": "Intercoms",
    "other": "Other devices",
    "security": "Security",
    "beams": "Beams lights",
}


def _location_factory():
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item):
        item.set_child(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=24))

    def bind(_factory, item):
        name = item.get_item().get_string()
        item.get_child().set_label(name)
        item.get_child().set_tooltip_text(name)

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    return factory


class DevicesPage(Gtk.ScrolledWindow):
    """Overview rendering is cache-only, including when the page is hidden."""

    def __init__(
        self,
        *,
        on_show_cameras: Callable[[], None] | None = None,
        on_show_security: Callable[[], None] | None = None,
        on_open_camera: Callable[[int], None] | None = None,
        on_open_security: Callable | None = None,
    ) -> None:
        super().__init__(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            hexpand=True,
            vexpand=True,
        )
        self._on_show_cameras = on_show_cameras
        self._on_show_security = on_show_security
        self._on_open_camera = on_open_camera
        self._on_open_security = on_open_security
        self._index = DeviceIndex()
        self._index_owner = None
        self._result_rows = []
        self._result_limit = 40
        self._shown_results = ()
        self._visible = False
        self._dialog = None
        self._chime_rows = []
        self._session = _ChimeViewSession(
            self._snapshot_changed, self._account_retired, provider=lambda: get_client()
        )
        self._lighting_session = _LightViewSession(
            self._lighting_changed, self._lighting_retired, provider=lambda: get_client()
        )
        self._intercom_session = IntercomViewSession(
            self._intercom_changed, self._intercom_retired, provider=lambda: get_client()
        )
        self._intercom_rows = []
        self._beams_rows = []
        self._beams_session = BeamsViewSession(
            self._beams_changed, self._account_retired, provider=lambda: get_client()
        )
        self._light_location_ids = ()
        self._light_selected_id = None
        self._light_location_epoch = None
        self._light_updating = False
        self._light_rows = []
        self._light_needs_groups = False
        self._light_force_groups = False
        self._inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self._inner.add_css_class("page-scroll-content")
        clamp = Adw.Clamp(maximum_size=1180, tightening_threshold=900)
        clamp.set_child(self._inner)
        self.set_child(clamp)
        self._build_ui()
        self.refresh()

    def focus_search(self):
        self._device_search.grab_focus()
        self._device_search.select_region(0, -1)

    def _build_ui(self):
        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        heading.append(Gtk.Label(label="Devices", xalign=0, css_classes=["halo-page-heading"]))
        heading.append(
            Gtk.Label(
                label="Your connected devices, organized by type.",
                xalign=0,
                wrap=True,
                css_classes=["halo-page-subtitle"],
            )
        )
        self._inner.append(heading)
        self._device_search = Gtk.SearchEntry(
            placeholder_text="Search cached devices and locations",
            hexpand=True,
        )
        self._device_search.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Search cached devices"]
        )
        self._device_search.connect("search-changed", self._search_changed)
        self._inner.append(self._device_search)
        filters = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=6,
            column_spacing=6,
            row_spacing=6,
            halign=Gtk.Align.START,
        )
        self._selected_family = "all"
        first = None
        for key, label in (
            ("all", "All devices"),
            ("cameras", "Cameras"),
            ("security", "Security"),
            ("chimes", "Chimes"),
            ("lighting", "Lighting"),
            ("intercoms", "Intercoms"),
        ):
            button = Gtk.ToggleButton(label=label, css_classes=["pill"])
            if first is None:
                first = button
                button.set_active(True)
            else:
                button.set_group(first)
            button.connect("toggled", self._device_family_changed, key)
            filters.append(button)
        self._inner.append(filters)
        self._results = Adw.PreferencesGroup(title="Matches", visible=False)
        self._inner.append(self._results)
        self._more_results = Gtk.Button(label="Show more", halign=Gtk.Align.CENTER, visible=False)
        self._more_results.connect("clicked", self._show_more)
        self._inner.append(self._more_results)

        self._account_group = Adw.PreferencesGroup(title="Connected devices")
        self._account_group.add_css_class("halo-device-group")
        self._inner.append(self._account_group)
        self._summary_row = Adw.ActionRow(title="Account inventory", use_markup=False)
        self._summary_row.add_prefix(Gtk.Image(icon_name="preferences-system-devices-symbolic"))
        self._device_count_label = Gtk.Label(label="0", css_classes=["numeric", "dim-label"])
        self._summary_row.add_suffix(self._device_count_label)
        self._account_group.add(self._summary_row)
        self._camera_row = Adw.ActionRow(title="Cameras", use_markup=False)
        self._camera_row.add_prefix(Gtk.Image(icon_name="camera-video-symbolic"))
        if self._on_show_cameras is not None:
            self._camera_row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            self._camera_row.set_activatable(True)
            self._camera_row.connect("activated", lambda _row: self._on_show_cameras())
        self._account_group.add(self._camera_row)
        if self._on_show_security is not None:
            security_row = Adw.ActionRow(
                title="Security sensors",
                subtitle="Alarm status, sensors, and supported controls",
                activatable=True,
                use_markup=False,
            )
            security_row.add_prefix(Gtk.Image(icon_name="security-medium-symbolic"))
            security_row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            security_row.connect("activated", lambda _row: self._on_show_security())
            self._account_group.add(security_row)
        self._chime_group = Adw.PreferencesGroup(
            title="Chimes",
            description="Standalone plug-in Ring Chimes. Legacy controls are experimental.",
        )
        self._chime_group.add_css_class("halo-device-group")
        self._refresh_button = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        self._refresh_button.set_tooltip_text("Refresh Chime inventory")
        self._refresh_button.connect("clicked", lambda *_: self._fetch(force=True))
        self._chime_group.set_header_suffix(self._refresh_button)
        self._inner.append(self._chime_group)
        self._chime_message = Gtk.Label(
            wrap=True, xalign=0, use_markup=False, css_classes=["dim-label", "caption"]
        )
        self._inner.append(self._chime_message)
        self._build_lighting()
        self._build_beams()
        self._intercom_group = Adw.PreferencesGroup(
            title="Intercoms",
            description="Reported status and entrance release with confirmation. "
            "Calling remains in the Ring app.",
        )
        self._intercom_group.add_css_class("halo-device-group")
        self._intercom_refresh = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        self._intercom_refresh.connect("clicked", lambda *_: self._fetch_intercoms(force=True))
        self._intercom_group.set_header_suffix(self._intercom_refresh)
        self._inner.append(self._intercom_group)
        self._intercom_message = Gtk.Label(
            wrap=True, xalign=0, use_markup=False, css_classes=["dim-label", "caption"]
        )
        self._inner.append(self._intercom_message)
        self._device_sections = (
            ("chimes", self._chime_group, self._chime_message),
            ("lighting", self._light_group, self._light_message),
            ("lighting", self._beams_group, self._beams_message),
            ("intercoms", self._intercom_group, self._intercom_message),
        )
        self._search_empty = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title="No matches in cached devices",
            description=(
                "Try another name or category. "
                "Load a location in Light Groups to include its groups."
            ),
            visible=False,
        )
        self._inner.append(self._search_empty)

    def _device_family_changed(self, button, family):
        if button.get_active():
            self._selected_family = family
            self._search_changed()

    def _search_changed(self, *_args):
        self._result_limit = 40
        self._apply_inventory_filter()

    def _show_more(self, *_args):
        self._result_limit += 40
        self._apply_inventory_filter()

    def _apply_inventory_filter(self):
        """Search every cached location without changing selection or fetching data."""
        query = self._device_search.get_text().strip()
        family = self._selected_family
        searching = bool(query) or family in {"cameras", "security"}
        self._account_group.set_visible(not searching and family == "all")
        for key, group, message in self._device_sections:
            visible = not searching and family in {"all", key}
            group.set_visible(visible)
            message.set_visible(visible)
        matches = tuple(self._index.search(query, family)) if searching else ()
        shown = matches[: self._result_limit]
        self._results.set_visible(bool(matches))
        self._results.set_title(f"Search results ({len(matches)})")
        self._search_empty.set_visible(searching and not matches)
        self._more_results.set_visible(len(matches) > len(shown))
        if shown == self._shown_results:
            return
        for row in self._result_rows:
            self._results.remove(row)
        self._result_rows.clear()
        self._shown_results = shown
        for entry in shown:
            row = Adw.ActionRow(title=entry.title, subtitle=entry.subtitle, use_markup=False)
            row.set_title_lines(2)
            row.set_subtitle_lines(3)
            if entry.target:
                row.set_activatable(True)
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.connect("activated", self._open_result, entry)
            self._results.add(row)
            self._result_rows.append(row)

    def _open_result(self, row, entry):
        client = get_client()
        if (
            not self._visible
            or client is None
            or not client.is_authenticated
            or client is not self._index_owner
            or row not in self._result_rows
            or not entry.target
        ):
            return
        if entry.category == "cameras":
            if self._on_open_camera and client.get_device_by_id(entry.target[0]) is entry.camera:
                self._on_open_camera(*entry.target)
        elif entry.family == "security":
            location_id, asset_id, zid, epoch, generation = entry.target
            snapshot = client.get_alarm_snapshot()
            location = snapshot.find_location(location_id)
            asset = location.find_asset(asset_id) if location else None
            device = asset.find_device(zid) if asset else None
            if (
                self._on_open_security
                and snapshot.generation == generation
                and device is not None
                and device.epoch == epoch
            ):
                self._on_open_security(location_id, asset_id=asset_id, zid=zid)
        elif entry.family == "chimes":
            self._open_chime(row, *entry.target)
        elif entry.family == "intercoms":
            self.open_intercom(*entry.target)
        elif entry.family == "beams":
            self._open_beams(row, *entry.target)
        elif entry.family == "groups":
            self._open_light_group(row, *entry.target, from_search=True)

    def _update_index(self, client):
        if client is not self._index_owner:
            self._shown_results = None
            if self._index_owner is not None:
                self._device_search.set_text("")
            self._index_owner = client
        self._index = client_device_index(client)
        count, cameras, families = self._index.counts()
        groups = len(self._index.entries) - count
        self._device_count_label.set_label(str(count))
        if client is None:
            self._account_group.set_description("Connect your Ring account to load devices.")
            self._summary_row.set_subtitle("Sign in to load Ring devices")
            self._camera_row.set_subtitle("Sign in to load cameras")
        else:
            description = f"{count} {'device' if count == 1 else 'devices'} cached"
            if groups:
                description += f" · {groups} light {'group' if groups == 1 else 'groups'}"
            self._account_group.set_description(description)
            self._summary_row.set_subtitle(
                ", ".join(_FAMILY_LABELS.get(f, f.replace("_", " ").title()) for f in families)
                or "No devices cached"
            )
            camera_label = "camera" if cameras == 1 else "cameras"
            self._camera_row.set_subtitle(f"{cameras} {camera_label} linked to this account")
        self._apply_inventory_filter()

    def refresh(self) -> None:
        """Render cached snapshots; never start HTTP or a worker from here."""
        client = get_client()
        signed_in = client is not None and client.is_authenticated
        if self._session.active and (not signed_in or self._session.current() is None):
            self._session.close()
            self._close_dialog()
        snapshot = client.get_chime_snapshot() if signed_in else None
        self._update_index(client if signed_in else None)
        self._render_chimes(snapshot)
        beams = getattr(self, "_beams_session", None)
        if beams is not None:
            if beams.active and (not signed_in or beams.current() is None):
                beams.close()
                self._close_dialog()
            self._render_beams(
                client.get_beams_snapshot()
                if signed_in and hasattr(client, "get_beams_snapshot")
                else None
            )
        lighting = getattr(self, "_lighting_session", None)
        if lighting is not None:
            if lighting.active and (not signed_in or lighting.current() is None):
                lighting.close()
                self._close_dialog()
            lighting_snapshot = client.get_light_group_snapshot() if signed_in else None
            self._render_lighting(lighting_snapshot)
        intercoms = getattr(self, "_intercom_session", None)
        if intercoms is not None:
            if intercoms.active and (not signed_in or intercoms.current() is None):
                intercoms.close()
                self._close_dialog()
            self._render_intercoms(client.get_intercom_snapshot() if signed_in else None)

    def on_page_shown(self):
        self._visible = True
        self.refresh()
        client = get_client()
        beams = getattr(self, "_beams_session", None)
        if (
            beams is not None
            and client is not None
            and client.is_authenticated
            and hasattr(client, "get_beams_snapshot")
        ):
            beams.open(client)
        if client is not None and client.is_authenticated and self._session.open(client):
            self._fetch(force=False)
        lighting = getattr(self, "_lighting_session", None)
        if (
            lighting is not None
            and client is not None
            and client.is_authenticated
            and lighting.open(client)
        ):
            self._refresh_lighting(force=False)
        intercoms = getattr(self, "_intercom_session", None)
        if (
            intercoms is not None
            and client is not None
            and client.is_authenticated
            and intercoms.open(client)
        ):
            self._fetch_intercoms(force=False)

    def on_page_hidden(self):
        self._visible = False
        self._update_index(None)
        self._session.close()
        self._close_dialog()
        self._render_chimes(None)
        beams = getattr(self, "_beams_session", None)
        if beams is not None:
            beams.close()
            self._render_beams(None)
        lighting = getattr(self, "_lighting_session", None)
        if lighting is not None:
            lighting.close()
            self._render_lighting(None)
        intercoms = getattr(self, "_intercom_session", None)
        if intercoms is not None:
            intercoms.close()
            self._render_intercoms(None)

    def _account_retired(self):
        self._close_dialog()
        self.refresh()

    def _close_dialog(self):
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.retire()

    def _fetch(self, *, force):
        if not self._visible or self._session.current() is None:
            return
        client = self._session.client
        self._session.request("inventory", lambda: client.refresh_chimes(force=force))
        self._refresh_button.set_sensitive(not self._session.pending("inventory"))

    def _snapshot_changed(self, _snapshot, completed):
        if not self._visible:
            return
        self.refresh()
        if "inventory" in completed:
            future = completed["inventory"]
            try:
                if future is None:
                    raise RuntimeError
                future.result()
            except Exception:
                self._chime_message.set_label(
                    "Chime refresh unavailable. Last-known status may be stale."
                )

    def _render_chimes(self, snapshot):
        for row in self._chime_rows:
            self._chime_group.remove(row)
        self._chime_rows.clear()
        self._refresh_button.set_sensitive(
            self._visible and self._session.active and not self._session.pending("inventory")
        )
        if snapshot is None or not snapshot.devices:
            title = (
                "No Chimes reported"
                if snapshot is not None and snapshot.complete
                else "Chime inventory not loaded"
            )
            row = Adw.ActionRow(title=title, use_markup=False)
            self._chime_group.add(row)
            self._chime_rows.append(row)
        else:
            for device in snapshot.devices:
                row = Adw.ActionRow(title=device.name, use_markup=False)
                row.set_title_lines(2)
                row.set_subtitle_lines(0)
                reason = _write_reason(device)
                row.set_subtitle(
                    f"{device.model} · {_connection_text(device)}"
                    + (" · Read only" if reason else "")
                )
                row.add_prefix(Gtk.Image(icon_name="audio-speakers-symbolic"))
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.set_activatable(True)
                row.connect(
                    "activated",
                    self._open_chime,
                    device.api_id,
                    device.identity_epoch,
                    snapshot.generation,
                )
                self._chime_group.add(row)
                self._chime_rows.append(row)
        if snapshot is None:
            self._chime_message.set_label("Open Devices while signed in to read Chime status.")
        elif snapshot.status.value in {"stale", "error"}:
            self._chime_message.set_label(
                "Chime status is unavailable or stale. Refresh to check Ring's report."
            )
        elif not snapshot.complete:
            self._chime_message.set_label(
                "Chime inventory is incomplete; no devices are assumed removed."
            )
        else:
            self._chime_message.set_label(
                "Reported cloud status does not prove that a Chime speaker is reachable."
            )

    def _open_chime(self, _row, api_id, identity_epoch, generation):
        snapshot = self._session.current() if self._visible else None
        device = snapshot.find_device(api_id) if snapshot is not None else None
        if (
            device is None
            or snapshot.generation != generation
            or device.identity_epoch != identity_epoch
        ):
            return
        self._close_dialog()
        dialog = ChimeDetails(self._session.client, api_id)
        self._dialog = dialog
        dialog.connect("closed", self._dialog_closed)
        dialog.present(self)

    def _dialog_closed(self, dialog):
        if self._dialog is dialog:
            self._dialog = None

    def _build_beams(self):
        self._beams_group = Adw.PreferencesGroup(
            title="Individual Beams lights",
            description=(
                "Reported bridge-connected lights. Finite On and automatic controls "
                "are available for qualified owner devices."
            ),
        )
        self._beams_group.add_css_class("halo-device-group")
        self._beams_refresh = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        self._beams_refresh.connect("clicked", self._refresh_beams)
        self._beams_group.set_header_suffix(self._beams_refresh)
        self._inner.append(self._beams_group)
        self._beams_message = Gtk.Label(
            wrap=True, xalign=0, use_markup=False, css_classes=["dim-label", "caption"]
        )
        self._inner.append(self._beams_message)

    def _refresh_beams(self, *_args):
        session = self._beams_session
        if self._visible and session.current() is not None:
            session.request("inventory", lambda: session.client.refresh_alarm())

    def _beams_changed(self, snapshot, completed):
        if not self._visible:
            return
        self._render_beams(snapshot)
        self._update_index(get_client())
        if "inventory" in completed:
            try:
                self._beams_message.set_label(refresh_text(completed["inventory"].result()))
            except Exception:
                self._beams_message.set_label(
                    "Beams refresh unavailable. Existing reports may be stale."
                )

    def _render_beams(self, snapshot):
        for row in self._beams_rows:
            self._beams_group.remove(row)
        self._beams_rows.clear()
        self._beams_refresh.set_sensitive(
            self._visible
            and self._beams_session.active
            and not self._beams_session.pending("inventory")
        )
        if snapshot is None or not snapshot.lights:
            row = Adw.ActionRow(title="No individual Beams lights reported", use_markup=False)
            self._beams_group.add(row)
            self._beams_rows.append(row)
        else:
            for light in snapshot.lights:
                row = Adw.ActionRow(title=light.device.name or "Beams light", use_markup=False)
                row.set_title_lines(2)
                row.set_subtitle_lines(0)
                row.set_subtitle(
                    f"{light.location_name or 'Ring location'} · {reported_text(light)}"
                    + (" · Read only" if light.reason else "")
                )
                row.add_prefix(Gtk.Image(icon_name="weather-clear-symbolic"))
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.set_activatable(True)
                row.connect(
                    "activated",
                    self._open_beams,
                    light.identity,
                    light.device.epoch,
                    snapshot.generation,
                )
                self._beams_group.add(row)
                self._beams_rows.append(row)
        self._beams_message.set_label(
            "Inventory display limit reached; only the first 1,024 lights are shown."
            if snapshot and snapshot.truncated
            else "Light Groups and individual lights have separate reported states. "
            "Automatic may leave a light on."
        )

    def _open_beams(self, _row, identity, epoch, generation):
        snapshot = self._beams_session.current() if self._visible else None
        light = snapshot.find(identity) if snapshot else None
        if light is None or snapshot.generation != generation or light.device.epoch != epoch:
            return
        self._close_dialog()
        dialog = BeamsDetails(self._beams_session.client, identity)
        self._dialog = dialog
        dialog.connect("closed", self._dialog_closed)
        dialog.present(self)

    def _build_lighting(self):
        self._light_group = Adw.PreferencesGroup(
            title="Light Groups",
            description="Logical lighting groups, separate from physical device counts.",
        )
        self._light_group.add_css_class("halo-device-group")
        self._light_refresh = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
        self._light_refresh.set_tooltip_text(
            "Refresh lighting locations and the selected group list"
        )
        self._light_refresh.connect("clicked", lambda *_: self._refresh_lighting(force=True))
        self._light_group.set_header_suffix(self._light_refresh)
        location_row = Adw.ActionRow(title="Location", use_markup=False)
        self._light_location = Gtk.DropDown(model=Gtk.StringList.new([]), valign=Gtk.Align.CENTER)
        self._light_location.set_factory(_location_factory())
        self._light_location.set_hexpand(True)
        self._light_location.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Light Groups location"]
        )
        self._light_location.connect("notify::selected", self._light_location_changed)
        location_row.add_suffix(self._light_location)
        self._light_group.add(location_row)
        self._inner.append(self._light_group)
        self._light_message = Gtk.Label(
            wrap=True, xalign=0, use_markup=False, css_classes=["dim-label", "caption"]
        )
        self._inner.append(self._light_message)

    def _refresh_lighting(self, *, force):
        session = self._lighting_session
        snapshot = session.current()
        if not self._visible or snapshot is None or _retry_delay(snapshot) > 0:
            return
        selected = snapshot.find_location(self._light_selected_id)
        if selected is not None and _retry_delay(selected) > 0:
            return
        self._light_needs_groups = True
        self._light_force_groups = force
        session.request("locations", lambda: session.client.refresh_light_locations(force=force))

    def _lighting_retired(self):
        self._close_dialog()
        self._light_selected_id = None
        self._light_location_epoch = None
        self._render_lighting(None)
        self.refresh()

    def _lighting_changed(self, snapshot, completed):
        if not self._visible:
            return
        if self._lighting_session.current() is None:
            self._lighting_retired()
            return
        self._render_lighting(snapshot)
        self._update_index(get_client())
        if self._light_needs_groups and not self._lighting_session.pending("locations"):
            self._light_needs_groups = False
            location_id = self._light_selected_id
            if location_id is not None:
                force, self._light_force_groups = self._light_force_groups, False
                self._lighting_session.request(
                    "groups",
                    lambda: self._lighting_session.client.refresh_light_groups(
                        location_id, force=force
                    ),
                )
        for future in completed.values():
            try:
                if future is None:
                    raise RuntimeError
                future.result()
            except Exception:
                self._light_message.set_label(
                    "Lighting refresh unavailable; last-known evidence may be stale."
                )

    def _render_lighting(self, snapshot):
        for row in self._light_rows:
            self._light_group.remove(row)
        self._light_rows.clear()
        locations = snapshot.locations if snapshot is not None else ()
        selected = next(
            (loc for loc in locations if loc.location_id == self._light_selected_id), None
        )
        if selected is None and locations:
            selected = locations[0]
        selected_id = selected.location_id if selected is not None else None
        selected_epoch = selected.identity_epoch if selected is not None else None
        if (selected_id, selected_epoch) != (self._light_selected_id, self._light_location_epoch):
            self._close_dialog()
            self._lighting_session.cancel_read("groups")
            self._light_selected_id, self._light_location_epoch = selected_id, selected_epoch
            self._light_needs_groups = selected_id is not None
        self._light_updating = True
        self._light_location_ids = tuple(loc.location_id for loc in locations)
        self._light_location.set_model(Gtk.StringList.new([loc.name for loc in locations]))
        self._light_location.set_selected(
            self._light_location_ids.index(selected_id)
            if selected_id is not None
            else Gtk.INVALID_LIST_POSITION
        )
        self._light_location.set_sensitive(bool(locations) and self._visible)
        self._light_updating = False
        self._light_refresh.set_sensitive(
            self._visible
            and self._lighting_session.active
            and not self._lighting_session.pending("locations")
            and snapshot is not None
            and _retry_delay(snapshot) == 0
            and (selected is None or _retry_delay(selected) == 0)
        )
        if selected is None:
            title = (
                "No lighting locations reported"
                if snapshot is not None and snapshot.complete
                else "Lighting locations not loaded"
            )
            self._add_light_row(Adw.ActionRow(title=title, use_markup=False))
            self._light_message.set_label(
                "Choose a Ring location to load its existing logical groups."
            )
            return
        for group in selected.groups:
            count = group.member_count
            membership = "Member count unknown" if count is None else f"{count} reported members"
            row = Adw.ActionRow(
                title=group.name, subtitle=f"{_report_text(group)} · {membership}", use_markup=False
            )
            row.set_title_lines(2)
            row.set_subtitle_lines(0)
            row.add_prefix(Gtk.Image(icon_name="display-brightness-symbolic"))
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.set_activatable(True)
            row.connect(
                "activated",
                self._open_light_group,
                snapshot.generation,
                selected.location_id,
                selected.identity_epoch,
                group.group_id,
                group.identity_epoch,
            )
            self._add_light_row(row)
        if not selected.groups:
            title = (
                "No Light Groups reported at this location"
                if selected.complete
                else "Group list unavailable or not loaded"
            )
            self._add_light_row(Adw.ActionRow(title=title, use_markup=False))
        self._light_message.set_label(
            f"{len(selected.groups)} cached logical groups here. "
            "Other locations are loaded separately."
            if selected.has_inventory
            else "This location's group inventory has not been loaded completely."
        )
        if (
            not snapshot.complete
            or not selected.complete
            or snapshot.status.value in {"stale", "error"}
            or selected.status.value in {"stale", "error"}
        ):
            self._light_message.set_label(
                "Lighting inventory is unavailable or stale. "
                "Cached groups are not current evidence."
            )

    def _add_light_row(self, row):
        self._light_group.add(row)
        self._light_rows.append(row)

    def _light_location_changed(self, dropdown, _param):
        if self._light_updating:
            return
        index = dropdown.get_selected()
        if index >= len(self._light_location_ids):
            return
        location_id = self._light_location_ids[index]
        if location_id != self._light_selected_id:
            self._close_dialog()
            self._lighting_session.cancel_read("groups")
            self._light_selected_id = location_id
            snapshot = self._lighting_session.current()
            location = snapshot.find_location(location_id) if snapshot else None
            self._light_location_epoch = location.identity_epoch if location else None
            self._light_needs_groups = True
            self._lighting_changed(snapshot, {}) if snapshot is not None else None

    def _open_light_group(
        self,
        _row,
        generation,
        location_id,
        location_epoch,
        group_id,
        identity_epoch,
        *,
        from_search=False,
    ):
        snapshot = self._lighting_session.current() if self._visible else None
        location = snapshot.find_location(location_id) if snapshot else None
        group = snapshot.find_group(location_id, group_id) if snapshot else None
        if (
            group is None
            or location is None
            or snapshot.generation != generation
            or location.identity_epoch != location_epoch
            or group.identity_epoch != identity_epoch
            or (not from_search and location_id != self._light_selected_id)
        ):
            return
        self._close_dialog()
        dialog = LightGroupDetails(self._lighting_session.client, location_id, group_id)
        self._dialog = dialog
        dialog.connect("closed", self._dialog_closed)
        dialog.present(self)

    def _fetch_intercoms(self, *, force):
        snapshot = self._intercom_session.current()
        if not self._visible or snapshot is None or _intercom_retry(snapshot) > 0:
            return
        client = self._intercom_session.client
        self._intercom_session.request("inventory", lambda: client.refresh_intercoms(force=force))

    def _intercom_changed(self, snapshot, completed):
        if self._visible:
            self._render_intercoms(snapshot)
            self._update_index(get_client())

    def _intercom_retired(self):
        self._close_dialog()
        self._render_intercoms(None)
        self._update_index(None)

    def _render_intercoms(self, snapshot):
        for row in self._intercom_rows:
            self._intercom_group.remove(row)
        self._intercom_rows.clear()
        self._intercom_refresh.set_sensitive(
            self._visible
            and snapshot is not None
            and self._intercom_session.active
            and not self._intercom_session.pending("inventory")
            and _intercom_retry(snapshot) == 0
        )
        for device in snapshot.devices if snapshot else ():
            row = Adw.ActionRow(title=device.name, use_markup=False)
            row.set_title_lines(2)
            row.set_subtitle_lines(0)
            row.set_subtitle(
                f"{device.model} · Reported {device.connection}"
                + (" · stale" if not _intercom_fresh(device) else "")
            )
            row.add_prefix(Gtk.Image(icon_name="call-start-symbolic"))
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.set_activatable(True)
            row.connect(
                "activated",
                self._open_intercom_row,
                device.api_id,
                device.identity_epoch,
                snapshot.generation,
            )
            self._intercom_group.add(row)
            self._intercom_rows.append(row)
        if not self._intercom_rows:
            row = Adw.ActionRow(
                title="No Intercoms reported"
                if snapshot and snapshot.complete
                else "Intercom inventory not loaded",
                use_markup=False,
            )
            self._intercom_group.add(row)
            self._intercom_rows.append(row)
        message = (
            "Reported evidence is stale or unavailable. Reload to check."
            if snapshot and not snapshot.complete
            else "No physical lock or door-position state is inferred."
        )
        if snapshot and snapshot.omitted_events:
            message += f" Intercom alerts skipped this session: {snapshot.omitted_events}."
        self._intercom_message.set_label(message)

    def _open_intercom_row(self, _row, api_id, epoch, generation):
        return self.open_intercom(api_id, epoch, generation)

    def open_intercom(self, api_id, epoch, generation):
        snapshot = self._intercom_session.current() if self._visible else None
        device = snapshot.find_device(api_id) if snapshot else None
        if device is None or device.identity_epoch != epoch or snapshot.generation != generation:
            return False
        self._close_dialog()
        dialog = IntercomDetails(self._intercom_session.client, api_id)
        self._dialog = dialog
        dialog.connect("closed", self._dialog_closed)
        dialog.present(self)
        return True

    def close(self):
        self.on_page_hidden()

    def do_unroot(self):
        self.close()
        Gtk.ScrolledWindow.do_unroot(self)
