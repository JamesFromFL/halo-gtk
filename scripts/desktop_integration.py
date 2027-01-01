"""Bootstrap desktop integration without importing the GTK application."""

from __future__ import annotations

import argparse
import configparser
import importlib.util
import os
import re
import shlex
import stat
import tempfile
import time
from pathlib import Path


def _write_atomic(path: Path, contents: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, encoding="utf-8", delete=False
        ) as out:
            temporary = Path(out.name)
            os.fchmod(out.fileno(), mode)
            out.write(contents)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _matches_process(arguments: list[str], executable: str) -> bool:
    if not arguments:
        return False
    if arguments[0] == executable:
        return True
    return (
        len(arguments) > 1
        and re.fullmatch(r"python(?:\d+(?:\.\d+)*)?t?", Path(arguments[0]).name) is not None
        and arguments[1] == executable
    )


def _owned_app_pids(executable: str) -> set[int]:
    result = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            arguments = [
                os.fsdecode(value) for value in (entry / "cmdline").read_bytes().split(b"\0")
            ]
            if _matches_process(arguments, executable):
                result.add(int(entry.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return result


def _request_quit(executable: str, processes: set[int]) -> None:
    from gi.repository import Gio, GLib

    app_id = "io.github.JamesFromFL.HaloGtk"
    path = "/" + app_id.replace(".", "/")
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)

    def owner_info(method, value):
        return bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            method,
            GLib.Variant("(s)", (value,)),
            None,
            Gio.DBusCallFlags.NO_AUTO_START,
            3000,
            None,
        ).unpack()[0]

    # Never activate an absent app or send Quit to another installation
    # that happens to hold the application ID on this desktop.
    owner = owner_info("GetNameOwner", app_id)
    pid = owner_info("GetConnectionUnixProcessID", owner)
    if processes != {pid} or _owned_app_pids(executable) != {pid}:
        raise RuntimeError("The running checkout is not the application on this desktop")
    action = "quit-for-update"
    flags = Gio.DBusCallFlags.NO_AUTO_START
    bus.call_sync(
        owner,
        path,
        "org.gtk.Actions",
        "Describe",
        GLib.Variant("(s)", (action,)),
        None,
        flags,
        3000,
        None,
    )
    deadline = GLib.Variant("x", GLib.get_monotonic_time() + 30_000_000)
    bus.call_sync(
        owner,
        path,
        "org.gtk.Actions",
        "Activate",
        GLib.Variant("(sava{sv})", (action, [deadline], {})),
        None,
        flags,
        3000,
        None,
    )


def stop_app(executable: str) -> None:
    processes = _owned_app_pids(executable)
    if not processes:
        return
    try:
        _request_quit(executable, processes)
    except Exception as exc:
        if not _owned_app_pids(executable):
            return
        raise SystemExit(
            "Cannot request a safe exit from this checkout. Close Halo normally and retry."
        ) from exc
    deadline = time.monotonic() + 45
    while _owned_app_pids(executable):
        if time.monotonic() >= deadline:
            raise SystemExit("Halo is still busy. Wait for saves to finish and retry.")
        time.sleep(0.25)


def _launcher_command(executable: str) -> str:
    return "exec " + shlex.quote(executable) + ' "$@"'


def install_launcher(path: Path, executable: str) -> None:
    _write_atomic(path, f"#!/usr/bin/env bash\n{_launcher_command(executable)}\n", 0o755)


def _desktop_command(launcher: str) -> str:
    module_path = Path(__file__).resolve().parents[1] / "src/halo_gtk/desktop_entry.py"
    spec = importlib.util.spec_from_file_location("halo_desktop_entry", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Desktop Entry escaping helper is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.quote_exec_argument(launcher)


def _desktop(source: Path, launcher: str) -> str:
    command = _desktop_command(launcher)
    return (
        "\n".join(
            f"Exec={command}" if line.startswith("Exec=") else line
            for line in source.read_text(encoding="utf-8").splitlines()
        )
        + "\n"
    )


def install_desktop(path: Path, source: Path, launcher: str) -> None:
    _write_atomic(path, _desktop(source, launcher), 0o644)


def _owns_launcher(contents: str, executable: Path) -> bool:
    commands = [
        line.strip()
        for line in contents.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    return commands == [_launcher_command(str(executable))]


def _owns_menu(contents: str, launcher: Path) -> bool:
    # Menu labels and icons may have changed since installation. Only the
    # primary entry can identify our launcher, never a secondary action.
    menu = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    menu.optionxform = str
    try:
        menu.read_string(contents)
    except configparser.Error:
        return False
    command = menu.get("Desktop Entry", "Exec", fallback=None)
    return not menu.defaults() and command == _desktop_command(str(launcher))


def require_owned_checkout(launcher: Path, desktop: Path, executable: Path) -> None:
    for path, check, target in (
        (launcher, _owns_launcher, executable),
        (desktop, _owns_menu, launcher),
    ):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_size <= 256 * 1024
            and check(path.read_text(encoding="utf-8", errors="surrogateescape"), target)
        ):
            continue
        raise SystemExit(f"Preserving unrecognized desktop integration. Check {path}.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("stop", "launcher", "desktop", "check-owner"))
    parser.add_argument("path", type=Path)
    parser.add_argument("target", nargs="?")
    parser.add_argument("source", type=Path, nargs="?")
    args = parser.parse_args()
    if args.action == "stop":
        stop_app(str(args.path))
    elif args.action == "check-owner":
        if args.target is None or args.source is None:
            parser.error("check-owner requires a launcher, desktop and executable")
        require_owned_checkout(args.path, Path(args.target), args.source)
    elif args.action == "launcher":
        if args.target is None:
            parser.error("launcher requires an executable")
        install_launcher(args.path, args.target)
    else:
        if args.target is None or args.source is None:
            parser.error("desktop requires a launcher and source file")
        install_desktop(args.path, args.source, args.target)


if __name__ == "__main__":
    main()
