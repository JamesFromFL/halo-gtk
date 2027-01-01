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
    calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert calls[1].startswith(
        f"venv --system-site-packages --relocatable {checkout}/.halo-install."
    )
    assert calls[1].endswith("/candidate")
    assert [calls[0], *calls[2:]] == [
        f"--project {checkout} lock --check --offline",
        f"--project {checkout} sync --frozen --only-group build --no-build",
        f"--project {checkout} sync --frozen --no-dev --group build --no-build-isolation",
    ]
    assert not list(checkout.glob(".halo-install.*"))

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


@pytest.mark.parametrize(
    ("failure", "plugin_key"),
    [
        ("dependency", None),
        ("activation", None),
        ("after-swap", None),
        (None, None),
        (None, "GST_PLUGIN_PATH"),
        (None, "GST_PLUGIN_PATH_1_0"),
    ],
)
def test_staged_checkout_upgrade_and_failure_recovery(tmp_path, failure, plugin_key):
    """Use only local Git, disposable desktop paths and a deterministic fake uv."""
    remote = tmp_path / "upstream"
    checkout = tmp_path / "development checkout"
    home = tmp_path / "test home"
    tools = tmp_path / "tools"
    home.mkdir()
    tools.mkdir()
    remote.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{tools}:{os.environ['PATH']}",
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_STATE_HOME": str(home / "state"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "CHECKOUT": str(checkout),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "unrelated-environment"),
    }

    if plugin_key:
        env.pop("GST_PLUGIN_PATH_1_0", None)
        env.pop("GST_PLUGIN_PATH", None)
        data = Path(env["XDG_DATA_HOME"])
        if plugin_key == "GST_PLUGIN_PATH":
            env.pop("XDG_DATA_HOME")
            data = home / ".local/share"
        else:
            env["GST_PLUGIN_PATH"] = "/unversioned"
            env[plugin_key] = "/existing"
        plugins = data / "gstreamer-1.0/plugins"
        plugins.mkdir(parents=True)
        env["GST_REGISTRY"] = str(home / "registry.bin")
        env["GST_REGISTRY_1_0"] = str(home / "registry-1.bin")

    def git(repository, *args):
        return subprocess.check_output(
            ["git", "-C", repository, *args], text=True, env=env, timeout=10
        ).strip()

    git(remote, "init", "-q")
    git(remote, "config", "user.email", "test@example.invalid")
    git(remote, "config", "user.name", "Checkout fixture")
    for name in ["scripts", "data"]:
        shutil.copytree(
            REPO_ROOT / name,
            remote / name,
            ignore=shutil.ignore_patterns("__pycache__", "gschemas.compiled"),
        )
    shutil.copyfile(REPO_ROOT / ".gitignore", remote / ".gitignore")
    source = remote / "src/halo_gtk"
    source.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "src/halo_gtk/desktop_entry.py", source / "desktop_entry.py")
    (remote / "payload").write_text("old")
    git(remote, "add", ".")
    git(remote, "commit", "-qm", "Synthetic checkout")
    git(tmp_path, "clone", "-q", str(remote), str(checkout))
    original = git(checkout, "rev-parse", "HEAD")
    _write_executable(
        tools / "uv",
        r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
failure = os.environ.get("FAILURE")
checkout = Path(os.environ["CHECKOUT"])
if sys.argv[1] == "venv":
    env = Path(sys.argv[-1])
    assert str(env) == os.environ["UV_PROJECT_ENVIRONMENT"]
    if "CHECK_PLUGIN_ENV" in os.environ:
        import json
        keys = ("HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "GST_PLUGIN_PATH",
                "GST_PLUGIN_PATH_1_0", "GST_REGISTRY", "GST_REGISTRY_1_0")
        with open(os.environ["CHECK_PLUGIN_ENV"], "a") as out:
            print(json.dumps({key: os.getenv(key) for key in keys}), file=out)
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").touch()
    py = env / "bin/python"
    py.write_text('#!/bin/sh\nif [ "$FAILURE" = "after-swap" ] && '
                  '[ "$0" = "$CHECKOUT/.venv/bin/python" ]; then exit 1; fi\nexit 0\n')
    py.chmod(0o755)
elif "sync" in sys.argv:
    project = Path(sys.argv[2])
    if failure == "dependency" or (failure == "activation" and project == checkout):
        sys.exit("Cannot install a missing dependency")
    launcher = Path(os.environ["UV_PROJECT_ENVIRONMENT"]) / "bin/halo-gtk"
    launcher.write_text("#!/bin/sh\necho " + (project / "payload").read_text() + "\n")
    launcher.chmod(0o755)
""",
    )
    subprocess.run([checkout / "scripts/install.sh"], env=env, check=True, timeout=20)
    launcher = home / ".local/bin/halo-gtk"
    before = launcher.read_bytes()
    assert subprocess.check_output([launcher], env=env) == b"old\n"
    for build in ("flatpak-build", "flatpak-repo", ".flatpak-builder"):
        (checkout / build).mkdir()
        (checkout / build / "build-output").touch()
    assert not git(checkout, "status", "--porcelain")
    (remote / "payload").write_text("new")
    git(remote, "commit", "-qam", "Synthetic upgrade")
    if failure:
        env["FAILURE"] = failure
    if plugin_key:
        env["CHECK_PLUGIN_ENV"] = str(tmp_path / "plugin-env")
    result = subprocess.run(
        [checkout / "scripts/update.sh"], env=env, capture_output=True, text=True, timeout=25
    )
    assert bool(result.returncode) == bool(failure), result.stderr
    if plugin_key:
        preflight, activation = map(
            json.loads, Path(env["CHECK_PLUGIN_ENV"]).read_text().splitlines()
        )
        assert preflight[plugin_key] == os.pathsep.join(
            filter(None, [env.get(plugin_key), str(plugins)])
        )
        if plugin_key == "GST_PLUGIN_PATH_1_0":
            assert preflight["GST_PLUGIN_PATH"] == "/unversioned"
        for key in ("HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            assert preflight[key] != env.get(key)
        assert preflight["GST_REGISTRY"] is preflight["GST_REGISTRY_1_0"] is None
        assert activation == {key: env.get(key) for key in activation}
    expected = original if failure else git(remote, "rev-parse", "HEAD")
    assert git(checkout, "rev-parse", "HEAD") == expected
    assert launcher.read_bytes() == before
    assert subprocess.check_output([launcher], env=env) == (b"old\n" if failure else b"new\n")
    if failure == "dependency":
        assert "Fast-forward" not in result.stdout
    if failure in {"activation", "after-swap"}:
        assert "Restored the previous checkout" in result.stderr
    assert not list(checkout.glob(".halo-install.*"))
    assert not (tmp_path / "unrelated-environment").exists()


def test_checkout_swap_keeps_both_environments_and_skips_unmarked_stages(tmp_path):
    checkout = tmp_path / "checkout"
    shutil.copytree(REPO_ROOT / "scripts", checkout / "scripts")
    live = checkout / ".venv"
    swap = checkout / ".halo-install.a1bcdefg"
    unowned = checkout / ".halo-install.12345678"
    unowned.mkdir()
    (unowned / "previous").mkdir()
    first, second = live / "pyvenv.cfg", swap / "candidate/pyvenv.cfg"
    first.parent.mkdir()
    second.parent.mkdir(parents=True)
    first.write_text("old")
    second.write_text("new")
    command = ["python3", "-I", checkout / "scripts/managed_install.py"]
    subprocess.run([*command, "checkout-swap", swap], check=True, timeout=10)
    assert first.read_text() == "new" and second.read_text() == "old"
    subprocess.run([*command, "checkout-swap", swap, "--restore"], check=True, timeout=10)
    assert first.read_text() == "old" and second.read_text() == "new"
    subprocess.run([*command, "checkout-prune"], check=True, timeout=10)
    assert (unowned / "previous").is_dir()
    script = (checkout / "scripts/install.sh").read_text()
    assert "checkout-swap" in script and "mv -T" not in script


@pytest.mark.parametrize("changed", ["checkout", "desktop"])
def test_checkout_uninstall_preserves_other_checkout_or_changed_desktop(tmp_path, changed):
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    shutil.copytree(REPO_ROOT / "scripts", checkout / "scripts")
    shutil.copytree(REPO_ROOT / "data", checkout / "data")
    helper = checkout / "src/halo_gtk/desktop_entry.py"
    helper.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "src/halo_gtk/desktop_entry.py", helper)
    launcher = home / ".local/bin/halo-gtk"
    data = home / "data"
    desktop = data / "applications/io.github.JamesFromFL.HaloGtk.desktop"
    launcher.parent.mkdir(parents=True)
    desktop.parent.mkdir(parents=True)
    other = tmp_path / "other checkout" if changed == "checkout" else checkout
    launcher.write_text(
        "#!/usr/bin/env bash\nexec " + shlex.quote(str(other / ".venv/bin/halo-gtk")) + ' "$@"\n'
    )
    if changed == "checkout":
        subprocess.run(
            [
                "python3",
                checkout / "scripts/desktop_integration.py",
                "desktop",
                desktop,
                launcher,
                checkout / "data" / desktop.name,
            ],
            check=True,
            timeout=10,
        )
    else:
        desktop.write_text("custom menu entry")
    before = launcher.read_bytes(), desktop.read_bytes()
    result = subprocess.run(
        [checkout / "scripts/uninstall.sh"],
        env={**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(data)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode and "preserv" in result.stderr.lower()
    assert before == (launcher.read_bytes(), desktop.read_bytes())


def test_checkout_cleanup_preserves_unknown_previous_environment(tmp_path):
    checkout = tmp_path / "checkout"
    shutil.copytree(REPO_ROOT / "scripts", checkout / "scripts")
    current = checkout / ".venv"
    current.mkdir()
    (current / "pyvenv.cfg").write_text("external")
    (current / "keep").write_text("local data")
    command = ["python3", "-I", checkout / "scripts/managed_install.py"]
    for index in range(2):
        stage = checkout / f".halo-install.phase00{index}"
        (stage / "candidate").mkdir(parents=True)
        (stage / "candidate/pyvenv.cfg").write_text(str(index))
        subprocess.run([*command, "checkout-swap", stage], check=True, timeout=10)
        subprocess.run([*command, "checkout-prune", stage], check=True, timeout=10)
        assert (current / "pyvenv.cfg").read_text() == str(index)
        assert stage.exists() == (index == 0)
    assert (checkout / ".halo-install.phase000/candidate/keep").read_text() == "local data"


@pytest.mark.parametrize(
    "scenario",
    [
        "new-template",
        "launcher-comment",
        "missing-launcher",
        "both-missing",
        "wrong-menu",
        "duplicate-command",
        "action-only",
        "other-launcher",
        "dangling-launcher",
    ],
)
def test_checkout_uninstall_checks_the_installed_commands(tmp_path, scenario):
    from halo_gtk.desktop_entry import quote_exec_argument

    checkout = tmp_path / "checkout folder"
    home = tmp_path / "home % $"
    shutil.copytree(REPO_ROOT / "scripts", checkout / "scripts")
    helper = checkout / "src/halo_gtk/desktop_entry.py"
    helper.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "src/halo_gtk/desktop_entry.py", helper)
    launcher = home / ".local/bin/halo-gtk"
    menu = home / "data/applications/io.github.JamesFromFL.HaloGtk.desktop"
    template = checkout / "data" / menu.name
    for path in (launcher, menu, template):
        path.parent.mkdir(parents=True, exist_ok=True)
    template.write_text("[Desktop Entry]\nName=Halo\nExec=halo-gtk\n")
    command = f"Exec={quote_exec_argument(str(launcher))}\n"
    launcher.write_text(
        "#!/usr/bin/env bash\nexec " + shlex.quote(str(checkout / ".venv/bin/halo-gtk")) + ' "$@"\n'
    )
    menu.write_text("[Desktop Entry]\nName=Halo\n" + command)
    if scenario == "new-template":
        template.write_text("[Desktop Entry]\nName=New Title\nExec=halo-gtk\n")
    elif scenario == "launcher-comment":
        launcher.write_text(launcher.read_text() + "# Older launcher\n")
    elif scenario in {"missing-launcher", "both-missing", "wrong-menu"}:
        launcher.unlink()
        if scenario == "both-missing":
            menu.unlink()
        elif scenario == "wrong-menu":
            menu.write_text("[Desktop Entry]\nName=Halo\nExec=/other\n")
    elif scenario == "duplicate-command":
        menu.write_text(menu.read_text() + "Exec=/other\n")
    elif scenario == "action-only":
        menu.write_text("[Desktop Entry]\nExec=/other\n[Desktop Action Special]\n" + command)
    elif scenario == "other-launcher":
        launcher.write_text("exec /other\n" + launcher.read_text())
    elif scenario == "dangling-launcher":
        launcher.unlink()
        launcher.symlink_to(tmp_path / "missing")

    result = subprocess.run(
        [checkout / "scripts/uninstall.sh"],
        env={**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(home / "data")},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if scenario in {"new-template", "launcher-comment", "missing-launcher", "both-missing"}:
        assert result.returncode == 0, result.stderr
        assert not launcher.exists() and not menu.exists()
    else:
        assert result.returncode and "preserv" in result.stderr.lower()
        assert menu.is_file()
        assert os.path.lexists(launcher) == (scenario != "wrong-menu")
