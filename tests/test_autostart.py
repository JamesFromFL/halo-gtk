"""Tests for user autostart integration."""

from itertools import product
from types import SimpleNamespace

import pytest


def test_set_enabled_writes_user_autostart_file(tmp_path, monkeypatch):
    from halo_gtk import autostart

    autostart_file = tmp_path / "autostart" / "io.github.JamesFromFL.HaloGtk.desktop"
    monkeypatch.setattr(autostart, "AUTOSTART_DIR", autostart_file.parent)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", autostart_file)
    monkeypatch.setenv("HOME", "/home/test")

    autostart.set_enabled(True)

    contents = autostart_file.read_text()
    assert 'Exec="/home/test/.local/bin/halo-gtk"\n' in contents
    assert autostart.is_enabled() is True


def test_set_enabled_background_writes_background_command(tmp_path, monkeypatch):
    from halo_gtk import autostart

    autostart_file = tmp_path / "autostart" / "io.github.JamesFromFL.HaloGtk.desktop"
    monkeypatch.setattr(autostart, "AUTOSTART_DIR", autostart_file.parent)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", autostart_file)
    monkeypatch.setenv("HOME", "/home/test")

    autostart.set_enabled(True, background=True)

    contents = autostart_file.read_text()
    assert 'Exec="/home/test/.local/bin/halo-gtk" --background' in contents


def test_set_enabled_false_removes_user_autostart_file(tmp_path, monkeypatch):
    from halo_gtk import autostart

    autostart_file = tmp_path / "autostart" / "io.github.JamesFromFL.HaloGtk.desktop"

    monkeypatch.setattr(autostart, "AUTOSTART_DIR", autostart_file.parent)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", autostart_file)

    autostart.set_enabled(True)
    autostart.set_enabled(False)

    assert autostart.is_enabled() is False
    assert not autostart_file.exists()


def test_autostart_preserves_special_characters_in_executable(tmp_path, monkeypatch):
    from gi.repository import GLib

    from halo_gtk import autostart

    executable = '/home/a $() `x` &|%"\\/halo-gtk'
    autostart_file = tmp_path / "halo.desktop"
    monkeypatch.setattr(autostart, "AUTOSTART_DIR", tmp_path)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", autostart_file)
    monkeypatch.setattr(autostart, "_launcher", lambda: executable)

    autostart.set_enabled(True, background=True)

    desktop = GLib.KeyFile()
    desktop.load_from_file(str(autostart_file), GLib.KeyFileFlags.NONE)
    command = desktop.get_string("Desktop Entry", "Exec").replace("%%", "%")
    valid, arguments = GLib.shell_parse_argv(command)
    assert valid
    assert arguments == [executable, "--background"]


@pytest.mark.parametrize("symlink", [True, False])
def test_custom_entry_survives_startup_and_manual_changes(tmp_path, monkeypatch, symlink):
    from halo_gtk import autostart

    path = tmp_path / "halo.desktop"
    monkeypatch.setattr(autostart, "AUTOSTART_DIR", tmp_path)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", path)
    if symlink:
        path.symlink_to(tmp_path / "other")
    path.write_text("[Desktop Entry]\nHidden=true\n")
    assert not autostart.is_enabled()
    autostart.set_enabled(False)
    with pytest.raises(FileExistsError):
        autostart.set_enabled(True)
    assert path.read_text() == "[Desktop Entry]\nHidden=true\n"
    assert path.is_symlink() is symlink


def test_disabling_background_rewrites_login_entry_immediately(tmp_path, monkeypatch):
    from halo_gtk import autostart, settings_page

    path = tmp_path / "halo.desktop"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/unexpected")
    monkeypatch.setattr(autostart, "AUTOSTART_DIR", tmp_path)
    monkeypatch.setattr(autostart, "AUTOSTART_FILE", path)
    autostart.set_enabled(True, background=True)
    cfg = dict(autostart_login=True, background_service=True, autostart_background=True)
    page = settings_page.SettingsPage.__new__(settings_page.SettingsPage)
    page._refreshing = False
    page.refresh = page._apply_app_settings = lambda: None
    monkeypatch.setattr(settings_page._config, "load", cfg.copy)
    monkeypatch.setattr(settings_page._config, "save", cfg.update)
    page._on_background_toggled(SimpleNamespace(get_active=lambda: False), None)
    assert cfg == dict(autostart_login=True, background_service=False, autostart_background=False)
    assert "--background" not in path.read_text()
    assert str(tmp_path / ".local/bin/halo-gtk") in path.read_text()


@pytest.mark.parametrize("requested,service,login,hidden", tuple(product((False, True), repeat=4)))
def test_hidden_startup_requires_all_current_preferences(
    monkeypatch, requested, service, login, hidden
):
    from halo_gtk import app

    cfg = dict(autostart_login=login, background_service=service, autostart_background=hidden)
    monkeypatch.setattr(app._config, "load", cfg.copy)
    application = SimpleNamespace(
        _start_background=requested,
        _suppress_initial_activate=requested,
        _background_hold=False,
        _tray=SimpleNamespace(setup=lambda: None),
        hold=lambda: None,
    )
    app.RingApplication.apply_background_settings(application)
    assert application._start_background == (requested and service and login and hidden)
    assert application._suppress_initial_activate == application._start_background
    assert application._background_hold == service
