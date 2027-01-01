"""Primary keyboard routes, shared by application accelerators and menu."""

from gettext import gettext as _

DESTINATIONS = {
    "dashboard": _("Overview"),
    "cameras": _("Cameras"),
    "history": _("Activity"),
    "devices": _("Devices"),
    "alarm": _("Security"),
}

ACCELERATORS = {
    **{f"win.{page}": f"<alt>{i}" for i, page in enumerate(DESTINATIONS, 1)},
    "win.refresh-activity": "F5",
    "win.back": "<alt>Left",
    "win.search": "<primary>f",
    "app.settings": "<primary>comma",
    "app.quit": "<primary>q",
}
