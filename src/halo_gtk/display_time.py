"""Display time according to the desktop clock, without touching file formats."""

from datetime import datetime
from functools import cache
from locale import T_FMT, nl_langinfo

from gi.repository import Gio


@cache
def _desktop_clock():
    source = Gio.SettingsSchemaSource.get_default()
    schema = source.lookup("org.gnome.desktop.interface", True) if source else None
    if schema and schema.has_key("clock-format"):
        return Gio.Settings.new_full(schema, None, None)
    return None


def clock_label(local_time: datetime, *, seconds=False) -> str:
    clock = _desktop_clock()
    if clock is not None:
        twelve = clock.get_string("clock-format") == "12h"
    else:
        fmt = nl_langinfo(T_FMT)
        twelve = "%I" in fmt or "%r" in fmt
    if twelve and local_time.strftime("%p").strip():
        return local_time.strftime("%I:%M:%S %p" if seconds else "%I:%M %p").lstrip("0").rstrip()
    return local_time.strftime("%H:%M:%S" if seconds else "%H:%M")
