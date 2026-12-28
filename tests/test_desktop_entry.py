"""Literal argument handling for generated desktop files and process targeting."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from gi.repository import GLib

from halo_gtk.desktop_entry import quote_exec_argument


@pytest.mark.parametrize("path", ["/plain/halo", '/home/a $() `x` &|%"\\/halo'])
def test_desktop_exec_survives_both_desktop_and_shell_parsing(path):
    key_file = GLib.KeyFile()
    data = "[Desktop Entry]\nType=Application\nName=Halo\nExec=" + quote_exec_argument(path) + "\n"
    key_file.load_from_data(data, len(data), GLib.KeyFileFlags.NONE)
    # %% is the Desktop Entry literal-percent field code.
    command = key_file.get_string("Desktop Entry", "Exec").replace("%%", "%")
    valid, arguments = GLib.shell_parse_argv(command)
    assert valid
    assert arguments == [path]


@pytest.mark.parametrize("value", ["", "/path\nExec=bad", "/path\0bad"])
def test_desktop_exec_rejects_control_characters(value):
    with pytest.raises(ValueError):
        quote_exec_argument(value)


def test_process_target_requires_exact_owned_entrypoint_argument():
    path = Path(__file__).resolve().parents[1] / "scripts/desktop_integration.py"
    spec = importlib.util.spec_from_file_location("desktop_integration_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = "/checkout [special]+/.venv/bin/halo-gtk"
    assert module._matches_process(["/usr/bin/python3", target], target)
    assert module._matches_process([target], target)
    assert not module._matches_process(["/usr/bin/editor", target], target)
    assert not module._matches_process(["/usr/bin/python3", target + "-other"], target)
    assert not module._matches_process(["/usr/bin/python3", "/different", target], target)


def test_stop_without_a_bus_leaves_running_apps_untouched(tmp_path):
    target = tmp_path / 'checkout [special]+ $()"' / ".venv/bin/halo-gtk"
    target.parent.mkdir(parents=True)
    target.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    unrelated = tmp_path / "other.py"
    unrelated.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    app = subprocess.Popen([sys.executable, target])
    other = subprocess.Popen([sys.executable, unrelated, target])
    helper = Path(__file__).resolve().parents[1] / "scripts/desktop_integration.py"
    try:
        result = subprocess.run(
            [sys.executable, helper, "stop", target],
            env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={tmp_path}/missing"},
            timeout=10,
            capture_output=True,
            text=True,
        )
        assert result.returncode and "Close Halo normally" in result.stderr
        assert app.poll() is None
        assert other.poll() is None
    finally:
        for process in (app, other):
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


@pytest.mark.skipif(
    os.environ.get("HALO_NATIVE_LAYOUT_TESTS") != "1", reason="Requires a private session bus"
)
def test_stop_requests_normal_shutdown_only_for_matching_bus_owner(tmp_path):
    helper = Path(__file__).resolve().parents[1] / "scripts/desktop_integration.py"
    target = tmp_path / "checkout/.venv/bin/halo-gtk"
    target.parent.mkdir(parents=True)
    target.write_text(
        """
from gi.repository import Gio, GLib
application = Gio.Application(application_id='io.github.JamesFromFL.HaloGtk')
action = Gio.SimpleAction.new("quit-for-update", GLib.VariantType.new("x"))
def quit_for_update(action, deadline):
    assert deadline.get_int64() > GLib.get_monotonic_time()
    GLib.timeout_add(200, application.quit)
action.connect("activate", quit_for_update)
application.add_action(action)
application.hold()
application.connect("activate", lambda *_: print("ready", flush=True))
application.run(["halo-gtk"])
print("clean", flush=True)
"""
    )
    wrong = tmp_path / "different/.venv/bin/halo-gtk"
    wrong.parent.mkdir(parents=True)
    wrong.write_text('import time\nprint("ready", flush=True)\ntime.sleep(20)\n')
    driver = """
import subprocess, sys
target, wrong, helper = sys.argv[1:]
app = subprocess.Popen([sys.executable, target], stdout=subprocess.PIPE, text=True)
other = subprocess.Popen([sys.executable, wrong], stdout=subprocess.PIPE, text=True)
try:
    assert app.stdout.readline().strip() == other.stdout.readline().strip() == "ready"
    assert subprocess.run([sys.executable, helper, "stop", wrong], timeout=5).returncode
    assert app.poll() is None and other.poll() is None
    subprocess.run([sys.executable, helper, "stop", target], check=True, timeout=5)
    assert app.wait(timeout=2) == 0 and app.stdout.read().strip() == "clean"
    assert other.poll() is None
finally:
    for process in (app, other):
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
"""
    subprocess.run(
        ["dbus-run-session", "--", sys.executable, "-c", driver, target, wrong, helper],
        env={**os.environ, "HOME": str(tmp_path)},
        check=True,
        timeout=18,
    )
