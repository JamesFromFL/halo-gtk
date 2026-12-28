"""Exercise the actual tray and a reconnecting host on a private session bus."""

from __future__ import annotations

import argparse
import inspect
import os
import select
import subprocess
import sys
import time

from gi.repository import Gio, GLib

APP_ID = "io.github.JamesFromFL.HaloGtk"
WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_XML = """
<node><interface name="org.kde.StatusNotifierWatcher">
  <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
</interface></node>
"""


def tray_client():
    # Forward only this function to the installed Python interpreter. There
    # is no Gtk.Application, account, desktop session, display or media access.
    from gi.repository import GLib

    from halo_gtk.systray import SystemTray

    tray = SystemTray(object())
    loop = GLib.MainLoop()
    changes = []

    def inspect_tray():
        if tray._setup_pending or tray._watcher_signal_id is None:
            return True
        if not tray._registered_with_watcher and tray._retry_source_id is not None:
            return True
        current = "registered" if tray._registered_with_watcher else "waiting"
        if not changes or changes[-1] != current:
            print(current, flush=True)
            changes.append(current)
        if len(changes) == 5:
            loop.quit()
            return False
        return True

    tray.setup()
    GLib.timeout_add(20, inspect_tray)
    GLib.timeout_add_seconds(20, loop.quit)
    try:
        loop.run()
        assert changes == ["waiting", "registered", "waiting", "registered", "waiting"]
    finally:
        tray.shutdown()


def exercise(flatpak: bool) -> None:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    registrations = []

    def register(_bus, _sender, _path, _interface, _method, parameters, invocation):
        registrations.append(parameters.unpack()[0])
        invocation.return_value(None)

    watcher = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML)
    bus.register_object("/StatusNotifierWatcher", watcher.interfaces[0], register, None, None)
    command = [sys.executable, "-"]
    if flatpak:
        command = [
            "flatpak",
            "run",
            "--user",
            "--unshare=network",
            "--unshare=ipc",
            "--nosocket=pulseaudio",
            "--nosocket=x11",
            "--nosocket=wayland",
            "--nosocket=fallback-x11",
            "--nodevice=all",
            "--nofilesystem=host:reset",
            "--no-a11y-bus",
            "--no-documents-portal",
            "--env=GSETTINGS_BACKEND=memory",
            "--env=GTK_A11Y=none",
            "--command=python3",
            APP_ID,
            "-",
        ]

    def wait_for(state):
        deadline = time.monotonic() + 20
        context = GLib.MainContext.default()
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            if select.select([client.stdout], [], [], 0.01)[0]:
                line = client.stdout.readline().strip()
                assert line == state, (line, state)
                return
        raise TimeoutError(f"Waiting for tray to enter {state}")

    def dbus(method, args):
        return bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            method,
            args,
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        ).unpack()[0]

    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as client:
        try:
            client.stdin.write(inspect.getsource(tray_client) + "\ntray_client()\n")
            client.stdin.close()
            wait_for("waiting")
            for number in (1, 2):
                assert dbus("RequestName", GLib.Variant("(su)", (WATCHER, 4))) == 1
                wait_for("registered")
                assert len(registrations) == number and len(set(registrations)) == 1
                name = registrations[-1]
                assert name.startswith(APP_ID + ".")
                props = bus.call_sync(
                    name,
                    "/StatusNotifierItem",
                    "org.freedesktop.DBus.Properties",
                    "GetAll",
                    GLib.Variant("(s)", ("org.kde.StatusNotifierItem",)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    3000,
                    None,
                ).unpack()[0]
                assert props["IconName"] == APP_ID
                width, height, argb = props["IconPixmap"][0]
                assert width == height == 32 and len(argb) == width * height * 4
                assert max(argb[::4]) > 0 and len(set(argb)) > 2
                assert dbus("ReleaseName", GLib.Variant("(s)", (WATCHER,))) == 1
                wait_for("waiting")
            assert client.wait(timeout=5) == 0
        finally:
            if client.poll() is None:
                client.terminate()
    print("Registered tray icon twice across a watcher restart and read its artwork")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flatpak", action="store_true")
    options = parser.parse_args()
    if "HALO_SMOKE_PARENT_BUS" not in os.environ:
        os.environ["HALO_SMOKE_PARENT_BUS"] = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        os.execvp("dbus-run-session", ["dbus-run-session", "--", sys.executable, *sys.argv])
    if os.environ.pop("HALO_SMOKE_PARENT_BUS") == os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""):
        raise SystemExit("A private bus is required")
    exercise(options.flatpak)
