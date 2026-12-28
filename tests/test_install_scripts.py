"""Tests for the user-local installer and uninstaller."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_executable(path: Path, contents: str) -> None:
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize("special_paths", [False, True])
@pytest.mark.parametrize("relative_xdg", [False, True])
def test_desktop_install_and_uninstall_in_isolated_home(tmp_path, special_paths, relative_xdg):
    suffix = " $() &|%\"'`\\" if special_paths else ""
    home = tmp_path / ("home" + suffix)
    fake_bin = tmp_path / "bin"
    checkout = tmp_path / ("checkout" + suffix)
    fake_bin.mkdir()
    home.mkdir()
    shutil.copytree(REPO_ROOT / "scripts", checkout / "scripts")
    helper = checkout / "src/halo_gtk/desktop_entry.py"
    helper.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "src/halo_gtk/desktop_entry.py", helper)
    shutil.copytree(
        REPO_ROOT / "data",
        checkout / "data",
        ignore=shutil.ignore_patterns("gschemas.compiled"),
    )

    uv_log = tmp_path / "uv.log"
    _write_executable(
        fake_bin / "uv",
        """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

with Path(os.environ["UV_CALL_LOG"]).open("a", encoding="utf-8") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")

if len(sys.argv) > 1 and sys.argv[1] == "venv":
    bin_dir = Path(sys.argv[-1]) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = bin_dir / "python"
    python.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
    python.chmod(0o755)
""",
    )
    _write_executable(fake_bin / "pgrep", "#!/bin/sh\nexit 1\n")

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{fake_bin}:{env['PATH']}",
            "UV_CALL_LOG": str(uv_log),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_STATE_HOME": str(home / ".local/state"),
        }
    )
    if relative_xdg:
        for name in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            env[name] = "relative-xdg"

    launcher = home / ".local/bin/halo-gtk"
    desktop_file = home / ".local/share/applications/io.github.JamesFromFL.HaloGtk.desktop"
    outside = tmp_path / "unrelated"
    outside.write_text("preserve", encoding="utf-8")
    for path in (launcher, desktop_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside)

    subprocess.run(
        [checkout / "scripts/install.sh"],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=30,
    )

    schema = home / ".local/share/glib-2.0/schemas/io.github.JamesFromFL.HaloGtk.gschema.xml"
    icon = home / ".local/share/icons/hicolor/256x256/apps/io.github.JamesFromFL.HaloGtk.png"
    assert launcher.is_file()
    assert stat.S_IMODE(launcher.stat().st_mode) == 0o755
    assert f'exec {shlex.quote(str(checkout / ".venv/bin/halo-gtk"))} "$@"' in launcher.read_text(
        encoding="utf-8"
    )
    from halo_gtk.desktop_entry import quote_exec_argument

    assert f"Exec={quote_exec_argument(str(launcher))}" in desktop_file.read_text(encoding="utf-8")
    assert outside.read_text(encoding="utf-8") == "preserve"
    assert not launcher.is_symlink()
    assert not desktop_file.is_symlink()

    arguments_log = tmp_path / "arguments.json"
    env["HALO_ARGUMENTS_LOG"] = str(arguments_log)
    _write_executable(
        checkout / ".venv/bin/halo-gtk",
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        'with open(os.environ["HALO_ARGUMENTS_LOG"], "w") as out: json.dump(sys.argv[1:], out)\n',
    )
    arguments = ["--test", "literal $() &|%\"'`\\", "two words"]
    subprocess.run([launcher, *arguments], env=env, check=True, timeout=10)
    assert json.loads(arguments_log.read_text(encoding="utf-8")) == arguments
    assert not (tmp_path / "relative-xdg").exists()
    assert schema.is_file()
    assert icon.is_file()
    assert uv_log.read_text(encoding="utf-8").splitlines() == [
        f"--project {checkout} lock --check",
        f"venv --system-site-packages {checkout}/.venv",
        f"--project {checkout} sync --frozen --no-dev",
    ]

    preserved = home / ".config/halo-gtk/settings.json"
    preserved.parent.mkdir(parents=True)
    preserved.write_text('{"preserved":true}\n', encoding="utf-8")
    autostart = home / ".config/autostart/io.github.JamesFromFL.HaloGtk.desktop"
    autostart.parent.mkdir(parents=True)
    if special_paths:
        autostart.write_text("[Desktop Entry]\n", encoding="utf-8")
    else:
        from halo_gtk import APP_ID

        autostart.write_text(
            "[Desktop Entry]\nType=Application\nName=Halo\nComment=Start Halo\n"
            f"Exec={quote_exec_argument(str(launcher))}\nIcon={APP_ID}\n"
            "Terminal=false\nX-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    subprocess.run(
        [checkout / "scripts/uninstall.sh"],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=30,
    )

    assert not launcher.exists()
    assert not desktop_file.exists()
    assert not schema.exists()
    assert not icon.exists()
    if special_paths:
        assert autostart.read_text() == "[Desktop Entry]\n"
    else:
        assert not autostart.exists()
    assert preserved.read_text(encoding="utf-8") == '{"preserved":true}\n'
    assert outside.read_text(encoding="utf-8") == "preserve"


def test_installer_validates_live_media_runtime_contract():
    installer = (REPO_ROOT / "scripts/install.sh").read_text(encoding="utf-8")

    for namespace in ("Adw", "GdkPixbuf", "GioUnix", "Graphene", "Gst", "Gtk", "Notify", "Secret"):
        assert f"require_gi_namespace {namespace} " in installer

    assert "require_adw_version" in installer
    assert "(1, 5)" in installer

    for element in (
        "appsink",
        "appsrc",
        "audioconvert",
        "audioresample",
        "capsfilter",
        "gtk4paintablesink",
        "playbin",
        "pulsesrc",
        "queue",
        "videoconvert",
        "volume",
    ):
        assert f"require_gst_element {element} " in installer

    assert "pulsesink pipewiresink autoaudiosink" in installer
