"""Managed release transactions use temporary Git repositories and fake runtimes."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/managed_install.py"
spec = importlib.util.spec_from_file_location("managed_install", SCRIPT)
managed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(managed)


def git(repository, *arguments):
    return subprocess.check_output(["git", "-C", str(repository), *arguments], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    path = tmp_path / "source checkout"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "synthetic@example.invalid")
    git(path, "config", "user.name", "Synthetic fixture")
    (path / "pyproject.toml").write_text('[project]\nname = "halo-gtk"\n')
    (path / "uv.lock").write_text("version = 1\n")
    (path / "payload").write_text("committed content")
    git(path, "add", ".")
    git(path, "commit", "-qm", "Synthetic release one")
    return path


@pytest.fixture
def manager(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    result = managed.Manager(home / ".local/share/halo-gtk/managed", home=home)
    monkeypatch.setattr(managed.Manager, "_build", fake_build)
    monkeypatch.setattr(managed.Manager, "_health", fake_health)
    return result


def fake_build(self, release, *, uv, python):
    assert release.parent == self.root / "releases"
    assert managed.RELEASE_ID.fullmatch(release.name)
    executable = release / ".venv/bin/python"
    executable.parent.mkdir(parents=True)
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "Path(os.environ['HALO_TEST_RESULT']).write_text(json.dumps({'args':sys.argv[1:],"
        "'schema':os.environ['GSETTINGS_SCHEMA_DIR']}))\n"
        "if '--hold' in sys.argv:\n"
        "    while not Path(os.environ['HALO_TEST_RELEASE']).exists(): time.sleep(.01)\n"
    )
    executable.chmod(0o755)
    (release / "assets/schemas").mkdir(parents=True)
    (release / "assets/icon.png").write_bytes(b"synthetic icon")


def fake_health(self, release):
    assert (release / ".venv/bin/python").exists()
    return {"python": "synthetic", "gtk": [4, 22], "adw": [1, 9]}


def stage(manager, repository):
    with manager.lock():
        return manager.stage(repository, "HEAD")


def activate(manager, name, **kwargs):
    with manager.lock():
        manager.activate(name, **kwargs)


def two_releases(manager, repository):
    old = stage(manager, repository)
    activate(manager, old)
    (repository / "payload").write_text("second committed version")
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "Synthetic release two")
    return old, stage(manager, repository)


def snapshots(manager):
    return {key: managed.file_snapshot(path) for key, path in manager.assets.items()}


def test_stage_uses_only_committed_ref_and_keeps_final_environment_path(manager, repository):
    committed = git(repository, "rev-parse", "HEAD")
    (repository / "payload").write_text("dirty edit preserved")
    (repository / "untracked").write_text("private data never staged")
    name = stage(manager, repository)
    release = manager.release(name)
    assert manager.manifest(name)["revision"] == committed
    assert (release / "source/payload").read_text() == "committed content"
    assert not (release / "source/untracked").exists()
    assert (repository / "payload").read_text() == "dirty edit preserved"
    assert manager.pointer("current") is None
    assert not any(path.exists() for path in manager.assets.values())
    assert manager.status()["releases"][0]["validated"] is True


@pytest.mark.parametrize("ref", ["does-not-exist", "--output=/tmp/unexpected", "HEAD:payload"])
def test_stage_requires_local_commit(manager, repository, ref):
    with manager.lock(), pytest.raises(managed.InstallError):
        manager.stage(repository, ref)
    assert manager.pointer("current") is None


def test_source_symlink_is_rejected_without_following_target(manager, repository, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (repository / "link").symlink_to(outside)
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "Unsafe source fixture")
    with pytest.raises(managed.InstallError, match="Unsafe"):
        stage(manager, repository)
    assert outside.read_text() == "keep"


@pytest.mark.parametrize("failure", ["build", "health"])
def test_stage_failure_preserves_active_release_and_keeps_candidate_diagnostics(
    manager, repository, monkeypatch, failure
):
    old = stage(manager, repository)
    activate(manager, old)
    before = snapshots(manager)

    def fail(*args, **kwargs):
        raise managed.InstallError("synthetic qualification failure")

    git(repository, "commit", "--allow-empty", "-qm", "Candidate with a new revision")
    monkeypatch.setattr(manager, "_build" if failure == "build" else "_health", fail)
    with pytest.raises(managed.InstallError):
        stage(manager, repository)
    assert manager.pointer("current") == old
    assert snapshots(manager) == before
    assert any(not item["validated"] for item in manager.status()["releases"])
    assert not list(manager.root.glob("stage-*/source*"))
    assert len(manager.prune()) == 1
    assert manager.pointer("current") == old


def test_activate_rollback_twice_preserves_shared_user_data(manager, repository):
    settings = manager.home / ".config/halo-gtk/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b'{"existing":true}')
    media = manager.root.parent / "recording.mp4"
    media.write_bytes(b"user media")
    old, new = two_releases(manager, repository)
    activate(manager, new)
    assert manager.pointer("current") == new
    assert manager.pointer("previous") == old
    with manager.lock():
        manager.rollback()
        assert manager.pointer("current") == old
        manager.rollback()
        assert manager.pointer("current") == new
    assert settings.read_bytes() == b'{"existing":true}'
    assert media.read_bytes() == b"user media"
    assert not manager.journal.exists()


def test_explicit_checkout_migration_restores_exact_original_files(manager, repository):
    for key, path in manager.assets.items():
        path.parent.mkdir(parents=True)
        path.write_bytes(("original " + key + " $%\\\n").encode())
        path.chmod(0o700 if key == "launcher" else 0o600)
    originals = snapshots(manager)
    name = stage(manager, repository)
    with pytest.raises(managed.InstallError, match="replace-checkout"):
        activate(manager, name)
    assert snapshots(manager) == originals
    activate(manager, name, replace_checkout=True)
    assert snapshots(manager) != originals
    with manager.lock():
        manager.uninstall()
    assert snapshots(manager) == originals
    assert not list((manager.root / "releases").iterdir())
    assert manager.pointer("current") is None


@pytest.mark.parametrize(
    "point",
    [
        "prepared",
        "asset-launcher",
        "asset-desktop",
        "published",
        "previous",
        "current",
        "activated",
    ],
)
def test_handled_transaction_failure_restores_old_release(manager, repository, monkeypatch, point):
    old, new = two_releases(manager, repository)
    before = snapshots(manager)

    def fail(name):
        if name == point:
            raise OSError("synthetic full disk")

    monkeypatch.setattr(manager, "checkpoint", fail)
    with pytest.raises(OSError, match="full disk"):
        activate(manager, new)
    assert manager.pointer("current") == old
    assert manager.pointer("previous") is None
    assert snapshots(manager) == before
    assert not manager.journal.exists()


def test_post_activation_health_failure_rolls_back(manager, repository, monkeypatch):
    old, new = two_releases(manager, repository)
    before = snapshots(manager)

    def health(release):
        if manager.pointer("current") == new:
            raise managed.InstallError("shared library unavailable")
        return fake_health(manager, release)

    monkeypatch.setattr(manager, "_health", health)
    with pytest.raises(managed.InstallError, match="shared library"):
        activate(manager, new)
    assert manager.pointer("current") == old
    assert snapshots(manager) == before


@pytest.mark.parametrize(
    "point",
    [
        "prepared",
        "asset-launcher",
        "asset-desktop",
        "published",
        "previous",
        "current",
        "activated",
        "committed",
    ],
)
def test_actual_process_exit_recovery_is_idempotent(manager, repository, point):
    old, new = two_releases(manager, repository)
    before = snapshots(manager)
    code = """
import importlib.util, os, sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('managed', sys.argv[1])
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
manager=m.Manager(Path(sys.argv[2]), home=Path(sys.argv[3]))
manager._health=lambda *_: {'synthetic':True}
manager.checkpoint=lambda name: os._exit(77) if name==sys.argv[5] else None
with manager.lock(): manager.activate(sys.argv[4])
"""
    result = subprocess.run(
        [sys.executable, "-c", code, SCRIPT, manager.root, manager.home, new, point],
        timeout=10,
        check=False,
    )
    assert result.returncode == 77
    assert manager.journal.exists()
    with manager.lock():
        assert manager.recover()
        assert not manager.recover()
    assert manager.pointer("current") == (new if point == "committed" else old)
    assert snapshots(manager) == before


def test_one_shot_fsync_failure_is_recoverable(manager, repository, monkeypatch):
    old, new = two_releases(manager, repository)
    original = managed.os.fsync
    failed = False

    def fail_once(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("synthetic fsync failure")
        return original(fd)

    monkeypatch.setattr(managed.os, "fsync", fail_once)
    with pytest.raises(OSError, match="fsync"):
        activate(manager, new)
    with manager.lock():
        manager.recover()
    assert manager.pointer("current") == old


@pytest.mark.parametrize("operation", ["activate", "uninstall", "rollback"])
def test_running_release_lease_defers_without_signalling(manager, repository, operation):
    old, new = two_releases(manager, repository)
    activate(manager, new)
    with manager.lease(new, shared=True), manager.lock(), pytest.raises(managed.Busy):
        if operation == "activate":
            manager.activate(old)
        else:
            getattr(manager, operation)()
    assert manager.pointer("current") == new


def test_lock_serializes_installation_and_launcher(manager):
    with manager.lock():
        with pytest.raises(managed.Busy), manager.lock():
            pass
        with pytest.raises(managed.Busy), manager.lock(shared=True):
            pass


@pytest.mark.parametrize("asset", ["launcher", "desktop"])
def test_changed_desktop_file_is_never_overwritten_or_removed(manager, repository, asset):
    old, new = two_releases(manager, repository)
    manager.assets[asset].write_text("external modification")
    with pytest.raises(managed.InstallError, match="changed"):
        activate(manager, new)
    with manager.lock(), pytest.raises(managed.InstallError, match="changed"):
        manager.uninstall()
    assert manager.assets[asset].read_text() == "external modification"
    assert manager.pointer("current") == old


def test_uninstall_cleanup_interruption_retries_only_owned_releases(
    manager, repository, monkeypatch
):
    old, new = two_releases(manager, repository)
    activate(manager, new)

    class Interrupted(BaseException):
        pass

    def fail(name):
        if name.startswith("removed-"):
            raise Interrupted()

    monkeypatch.setattr(manager, "checkpoint", fail)
    with manager.lock(), pytest.raises(Interrupted):
        manager.uninstall()
    assert manager.journal.exists()
    assert manager.pointer("current") is None
    monkeypatch.setattr(manager, "checkpoint", lambda *_: None)
    with manager.lock():
        manager.recover()
        manager.uninstall()
    assert not list((manager.root / "releases").iterdir())
    assert not any(path.exists() for path in manager.assets.values())


def test_uninstall_asset_failure_restores_active_release(manager, repository, monkeypatch):
    old = stage(manager, repository)
    activate(manager, old)
    before = snapshots(manager)

    def fail(point):
        if point == "uninstall-launcher":
            raise OSError("synthetic publication failure")

    monkeypatch.setattr(manager, "checkpoint", fail)
    with manager.lock(), pytest.raises(OSError):
        manager.uninstall()
    assert manager.pointer("current") == old
    assert snapshots(manager) == before


@pytest.mark.parametrize("target", ["root", "release", "launcher", "desktop", "lock"])
def test_symlink_boundaries_are_rejected(manager, repository, tmp_path, target):
    outside = tmp_path / "outside"
    outside.mkdir()
    preserved = outside / "preserved"
    preserved.write_text("untouched")
    if target == "root":
        path = tmp_path / "link"
        path.symlink_to(outside, target_is_directory=True)
        with pytest.raises(managed.InstallError):
            managed.Manager(path / "halo-gtk/managed", home=manager.home)
    elif target == "release":
        name = "a" * 12 + "-" + "b" * 12 + "-" + "c" * 12
        (manager.root / "releases" / name).symlink_to(outside)
        with pytest.raises(managed.InstallError):
            manager.manifest(name)
    elif target == "lock":
        (manager.root / "install.lock").symlink_to(preserved)
        with pytest.raises(OSError), manager.lock():
            pass
    else:
        name = stage(manager, repository)
        path = manager.assets[target]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(preserved)
        with pytest.raises(OSError):
            activate(manager, name, replace_checkout=True)
    assert preserved.read_text() == "untouched"


@pytest.mark.parametrize("target", ["/etc", "releases/../outside", "releases/invalid"])
def test_unsafe_release_pointer_is_rejected(manager, target):
    (manager.root / "current").symlink_to(target)
    with pytest.raises(managed.InstallError, match="Unsafe"):
        manager.status()


def test_mutated_lock_and_data_format_block_activation(manager, repository):
    name = stage(manager, repository)
    lock = manager.release(name) / "source/uv.lock"
    lock.write_text("different dependency graph")
    with pytest.raises(managed.InstallError, match="lock changed"):
        activate(manager, name)
    other = stage(manager, repository)
    manifest_path = manager.release(other) / "release.json"
    manifest = managed.json_read(manifest_path)
    manifest["data_format"] = 2
    managed.json_write(manifest_path, manifest)
    with pytest.raises(managed.InstallError, match="Unsupported"):
        activate(manager, other)


@pytest.mark.parametrize("xdg", ["", "relative/path"])
def test_empty_relative_xdg_uses_home(tmp_path, monkeypatch, xdg):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", xdg)
    assert managed.default_root() == tmp_path / ".local/share/halo-gtk/managed"


def test_special_path_launcher_arguments_and_concrete_release_lease(
    tmp_path, repository, monkeypatch
):
    home = tmp_path / "home $() &|%\"'`\\"
    home.mkdir()
    manager = managed.Manager(home / ".local/share/halo-gtk/managed", home=home)
    monkeypatch.setattr(managed.Manager, "_build", fake_build)
    monkeypatch.setattr(managed.Manager, "_health", fake_health)
    old, new = two_releases(manager, repository)
    output = tmp_path / "result.json"
    release_signal = tmp_path / "allow-exit"
    env = {**os.environ, "HALO_TEST_RESULT": str(output), "HALO_TEST_RELEASE": str(release_signal)}
    arguments = ["--hold", "two words", "literal $%\\\"'`"]
    process = subprocess.Popen([manager.assets["launcher"], *arguments], env=env)
    try:
        deadline = time.monotonic() + 5
        while not output.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert output.exists()
        result = json.loads(output.read_text())
        assert result["args"] == ["-I", "-m", "halo_gtk", *arguments]
        assert result["schema"] == str(manager.release(old) / "assets/schemas")
        with pytest.raises(managed.Busy):
            activate(manager, new)
        release_signal.touch()
        assert process.wait(timeout=5) == 0
        activate(manager, new)
        assert manager.pointer("current") == new
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    from halo_gtk.desktop_entry import quote_exec_argument

    assert (
        "Exec=" + quote_exec_argument(str(manager.assets["launcher"]))
        in manager.assets["desktop"].read_text()
    )


def test_build_commands_pin_tools_and_frozen_lock(manager, tmp_path, monkeypatch):
    release = manager.root / "releases" / ("a" * 12 + "-" + "b" * 12 + "-" + "c" * 12)
    source = release / "source/data"
    source.mkdir(parents=True)
    (source / f"{managed.APP_ID}.gschema.xml").write_text("schema")
    icon = source / "icons/hicolor/256x256/apps" / f"{managed.APP_ID}.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"icon")
    calls = []

    def run(arguments, **kwargs):
        calls.append(([str(arg) for arg in arguments], kwargs))
        return "uv " + managed.UV_VERSION

    monkeypatch.setattr(manager, "_run", run)
    # Fixture replaces _build on the class; get the original from an isolated module.
    fresh_spec = importlib.util.spec_from_file_location("build_contract", SCRIPT)
    fresh = importlib.util.module_from_spec(fresh_spec)
    fresh_spec.loader.exec_module(fresh)
    fresh.Manager._build(manager, release, uv="pinned-uv", python="/system/python")
    assert calls[0][0] == ["pinned-uv", "--version"]
    assert calls[1][0][-3:] == ["lock", "--check", "--offline"]
    assert "--system-site-packages" in calls[2][0]
    assert calls[3][0][-5:] == ["sync", "--frozen", "--only-group", "build", "--no-build"]
    assert calls[4][0][-9:] == [
        "sync",
        "--frozen",
        "--no-dev",
        "--no-group",
        "audit",
        "--group",
        "build",
        "--no-build-isolation",
        "--no-editable",
    ]
    assert calls[3][1]["env"]["UV_PROJECT_ENVIRONMENT"] == str(release / ".venv")
    assert calls[3][1]["env"]["UV_PYTHON_DOWNLOADS"] == "never"
    assert calls[-1][0][0:2] == ["glib-compile-schemas", "--strict"]


def test_subprocess_timeout_kills_own_group_preserves_unrelated_process(tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child_file = tmp_path / "child.pid"
    code = """
import os, signal, subprocess, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path(sys.argv[1]).write_text(str(child.pid))
print('bounded command started', flush=True)
time.sleep(30)
"""
    try:
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            managed.command(
                [sys.executable, "-c", code, child_file],
                cwd=tmp_path,
                log=tmp_path / "command.log",
                timeout=0.2,
            )
        assert time.monotonic() - start < 5
        assert unrelated.poll() is None
        assert b"bounded command started" in (tmp_path / "command.log").read_bytes()
        child = Path("/proc") / child_file.read_text() / "stat"
        deadline = time.monotonic() + 2
        while (
            child.exists() and child.read_text().split()[2] != "Z" and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert not child.exists() or child.read_text().split()[2] == "Z"
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


def test_command_nonzero_retains_actionable_log(tmp_path):
    with pytest.raises(managed.InstallError, match="explanation"):
        managed.command(
            [sys.executable, "-c", "print('explanation'); raise SystemExit(3)"],
            cwd=tmp_path,
            log=tmp_path / "failed.log",
        )


@pytest.mark.parametrize("plugin_var", ["GST_PLUGIN_PATH", "GST_PLUGIN_PATH_1_0"])
def test_health_is_isolated_and_does_not_start_account_or_media(
    manager, repository, monkeypatch, plugin_var
):
    data = manager.home / "custom-data"
    plugins = data / "gstreamer-1.0/plugins"
    plugins.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv(plugin_var, "/existing")
    name = stage(manager, repository)
    calls = []

    def run(arguments, **kwargs):
        calls.append((arguments, kwargs))
        return '{"python":"synthetic"}'

    monkeypatch.setattr(manager, "_run", run)
    fresh_spec = importlib.util.spec_from_file_location("health_contract", SCRIPT)
    fresh = importlib.util.module_from_spec(fresh_spec)
    fresh_spec.loader.exec_module(fresh)
    fresh.Manager._health(manager, manager.release(name))
    assert len(calls) == 2
    for _arguments, kwargs in calls:
        assert kwargs["env"][plugin_var].split(os.pathsep) == ["/existing", str(plugins)]
        assert kwargs["env"]["XDG_DATA_HOME"] != str(data)
        assert kwargs["env"]["HOME"] != str(manager.home)
        assert kwargs["env"]["GSETTINGS_BACKEND"] == "memory"
        assert "/no-session-bus" in kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"]
        assert kwargs["timeout"] <= 45
    assert calls[1][0][-3:] == ["-m", "halo_gtk", "--help"]
    assert "ElementFactory.find" in fresh.HEALTH_CODE
    assert "ElementFactory.make" not in fresh.HEALTH_CODE


@pytest.mark.parametrize(
    "missing", ["old", "new", "previous", "installation_before", "before", "after"]
)
def test_truncated_journal_fails_gracefully_without_changing_files(manager, repository, missing):
    old, new = two_releases(manager, repository)
    before = snapshots(manager)
    transaction = {
        "format": 1,
        "phase": "prepared",
        "old": old,
        "new": new,
        "previous": None,
        "before": before,
        "after": before,
        "installation_before": managed.file_snapshot(manager.installation),
    }
    del transaction[missing]
    managed.json_write(manager.journal, transaction)
    with manager.lock(), pytest.raises(managed.InstallError, match="Invalid recovery"):
        manager.recover()
    assert manager.pointer("current") == old
    assert snapshots(manager) == before


def test_known_checkout_process_defers_explicit_migration(manager, repository, tmp_path):
    executable = tmp_path / "checkout/.venv/bin/halo-gtk"
    executable.parent.mkdir(parents=True)
    executable.write_text(f"#!{sys.executable}\nimport time; time.sleep(30)\n")
    executable.chmod(0o755)
    launcher = manager.assets["launcher"]
    launcher.parent.mkdir(parents=True)
    import shlex

    launcher.write_text("#!/usr/bin/env bash\nexec " + shlex.quote(str(executable)) + ' "$@"\n')
    launcher.chmod(0o755)
    name = stage(manager, repository)
    process = subprocess.Popen([launcher])
    try:
        deadline = time.monotonic() + 3
        while not managed.checkout_running(launcher) and time.monotonic() < deadline:
            time.sleep(0.01)
        with pytest.raises(managed.Busy, match="checkout app is running"):
            activate(manager, name, replace_checkout=True)
        assert process.poll() is None
        assert manager.pointer("current") is None
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.mark.parametrize("background", [False, True])
def test_uninstall_removes_only_exact_new_managed_autostart(manager, repository, background):
    name = stage(manager, repository)
    activate(manager, name)
    command = managed.quote_exec(str(manager.assets["launcher"]))
    if background:
        command += " --background"
    contents = (
        "[Desktop Entry]\nType=Application\nName=Halo\nComment=Start Halo\n"
        f"Exec={command}\nIcon={managed.APP_ID}\nTerminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    manager.autostart.parent.mkdir(parents=True)
    manager.autostart.write_text(contents)
    with manager.lock():
        manager.uninstall()
    assert not manager.autostart.exists()


def test_uninstall_preserves_custom_autostart(manager, repository):
    name = stage(manager, repository)
    activate(manager, name)
    manager.autostart.parent.mkdir(parents=True)
    manager.autostart.write_text("custom user autostart")
    with manager.lock():
        manager.uninstall()
    assert manager.autostart.read_text() == "custom user autostart"


def test_uninstall_preserves_unowned_release_and_removes_owned_launcher(
    manager, repository, capsys
):
    name = stage(manager, repository)
    activate(manager, name)
    unknown = manager.root / "releases" / ("a" * 12 + "-" + "b" * 12 + "-" + "c" * 12)
    unknown.mkdir()
    (unknown / "unrelated").write_text("preserve")
    with manager.lock():
        assert manager.prune() == []
        assert any(item.get("unrecognized") for item in manager.status()["releases"])
        manager.uninstall()
    assert "Keeping unrecognized" in capsys.readouterr().err
    assert manager.pointer("current") is None
    assert not any(path.exists() for path in manager.assets.values())
    assert (unknown / "unrelated").read_text() == "preserve"


def test_modified_file_during_crash_recovery_is_preserved(manager, repository, monkeypatch):
    old, new = two_releases(manager, repository)

    class Interrupted(BaseException):
        pass

    def fail(name):
        if name == "current":
            raise Interrupted()

    monkeypatch.setattr(manager, "checkpoint", fail)
    with pytest.raises(Interrupted):
        activate(manager, new)
    manager.assets["desktop"].write_text("outside edit")
    with manager.lock(), pytest.raises(managed.InstallError, match="outside"):
        manager.recover()
    assert manager.assets["desktop"].read_text() == "outside edit"
    assert manager.journal.exists()


def test_wrappers_managed_branch_precedes_checkout_mutations():
    scripts = SCRIPT.parent
    for name, command in (("install", "install"), ("update", "update"), ("uninstall", "uninstall")):
        text = (scripts / f"{name}.sh").read_text()
        assert '"${1:-}" == "--managed"' in text
        assert f'managed_install.py" {command}' in text
        if name == "update":
            assert text.index('managed_install.py" update') < text.index("git_here fetch")


def test_uninstall_does_not_follow_replaced_asset_parent(manager, repository, tmp_path):
    name = stage(manager, repository)
    activate(manager, name)
    launcher = manager.assets["launcher"]
    original_parent = launcher.parent
    moved = tmp_path / "user-directory"
    original_parent.rename(moved)
    original_parent.symlink_to(moved, target_is_directory=True)
    before = (moved / "halo-gtk").read_bytes()
    with manager.lock(), pytest.raises(managed.InstallError, match="symlink"):
        manager.uninstall()
    assert (moved / "halo-gtk").read_bytes() == before
    assert manager.pointer("current") == name


@pytest.mark.parametrize("action", ["install", "update", "uninstall"])
@pytest.mark.parametrize("profile", ["active", "changed-xdg", "interrupted"])
def test_plain_wrappers_preserve_managed_assets(manager, repository, action, profile, tmp_path):
    name = stage(manager, repository)
    activate(manager, name)
    data = manager.root.parent.parent
    if profile == "changed-xdg":
        data = tmp_path / "new data"
    elif profile == "interrupted":
        manager.installation.rename(manager.journal)
        manager.assets["launcher"].unlink()
    before = snapshots(manager)
    current = manager.pointer("current")
    result = subprocess.run(
        [SCRIPT.parent / f"{action}.sh"],
        env={**os.environ, "HOME": str(manager.home), "XDG_DATA_HOME": str(data)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "managed installer owns" in result.stderr
    assert str(manager.root) in result.stderr
    assert snapshots(manager) == before and manager.pointer("current") == current


def test_repeated_stage_and_prune_preserve_active_previous_and_leased(manager, repository):
    first, second = two_releases(manager, repository)
    activate(manager, second)
    assert stage(manager, repository) == second
    git(repository, "commit", "--allow-empty", "-qm", "Unactivated candidate")
    extra = stage(manager, repository)
    with manager.lease(extra, shared=True):
        assert manager.prune() == []
    assert manager.prune() == [extra]
    assert manager.pointer("current") == second and manager.pointer("previous") == first


def test_active_launcher_available_while_building(manager, repository, monkeypatch, tmp_path):
    first = stage(manager, repository)
    activate(manager, first)
    git(repository, "commit", "--allow-empty", "-qm", "Stage a new revision")
    result = tmp_path / "launch.json"

    def build_during_launch(release, *, uv, python):
        subprocess.run(
            [manager.assets["launcher"]],
            check=True,
            timeout=5,
            env={**os.environ, "HALO_TEST_RESULT": str(result)},
        )
        assert json.loads(result.read_text())["schema"] == str(
            manager.release(first) / "assets/schemas"
        )
        fake_build(manager, release, uv=uv, python=python)

    monkeypatch.setattr(manager, "_build", build_during_launch)
    monkeypatch.setattr(managed, "Manager", lambda root: manager)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "stage", "--repository", str(repository)])
    managed.main()


def test_unknown_release_activation_is_read_only(manager, repository):
    name = stage(manager, repository)
    activate(manager, name)
    missing = "d" * 12 + "-" + "e" * 12 + "-" + "f" * 12
    before = set(manager.root.rglob("*"))
    with pytest.raises(managed.InstallError, match="Missing managed directory"):
        activate(manager, missing)
    assert set(manager.root.rglob("*")) == before
    with manager.lock():
        assert not manager.prune()
        manager.uninstall()
    assert not list((manager.root / "releases").iterdir())


@pytest.mark.parametrize("asset", ["launcher", "desktop"])
def test_reactivate_restores_missing_asset_and_retains_previous(manager, repository, asset):
    old, new = two_releases(manager, repository)
    activate(manager, new)
    published = snapshots(manager)
    manager.assets[asset].unlink()
    activate(manager, new)
    assert snapshots(manager) == published
    assert manager.pointer("previous") == old
    manager.assets[asset].write_text("outside edit")
    with pytest.raises(managed.InstallError, match="changed"):
        activate(manager, new)
    assert manager.assets[asset].read_text() == "outside edit"


@pytest.mark.parametrize("boundary", ["cleanup-prepared", "cleanup-renamed", "partial"])
@pytest.mark.parametrize("operation", ["prune", "uninstall"])
def test_resumes_interrupted_cleanup_without_requiring_deleted_marker(
    manager, repository, monkeypatch, boundary, operation
):
    old, new = two_releases(manager, repository)

    def interrupt(name):
        if name == "cleanup-renamed" and boundary == "partial":
            destination = manager.root / managed.json_read(manager.cleanup)["destination"]
            (destination / "candidate.json").unlink()
            raise OSError("interrupted")
        if name == boundary:
            raise OSError("interrupted")

    monkeypatch.setattr(manager, "checkpoint", interrupt)
    with manager.lock(), pytest.raises(OSError, match="interrupted"):
        getattr(manager, operation)()
    assert manager.cleanup.exists()
    monkeypatch.setattr(manager, "checkpoint", lambda *_: None)
    with manager.lock():
        assert manager.recover()
        assert not manager.recover()
        getattr(manager, operation)()
    assert not list(manager.root.glob("removing-*"))
    assert not (manager.root / "releases" / new).exists()
    assert manager.pointer("current") == (old if operation == "prune" else None)


def test_legacy_interrupted_uninstall_preserves_unmarked_remnants(
    manager, repository, monkeypatch, capsys
):
    name = stage(manager, repository)
    activate(manager, name)
    directory = manager.release(name)

    def legacy_cleanup(*args, **kwargs):
        (directory / "candidate.json").unlink()
        raise OSError("previous installer interrupted")

    with monkeypatch.context() as patch, manager.lock():
        patch.setattr(manager, "_remove_releases", legacy_cleanup)
        with pytest.raises(OSError, match="previous installer"):
            manager.uninstall()

    with manager.lock():
        assert manager.recover()
        assert not manager.journal.exists()
        assert directory.exists()
        assert manager.status()["current"] is None
    assert "Keeping unmarked release" in capsys.readouterr().err


@pytest.mark.parametrize("phase", ["current", "committed"])
def test_launcher_recovers_update_before_acquiring_release_lease(
    manager, repository, monkeypatch, tmp_path, phase
):
    old, new = two_releases(manager, repository)

    class Interrupted(BaseException):
        pass

    def fail(point):
        if point == phase:
            raise Interrupted()

    monkeypatch.setattr(manager, "checkpoint", fail)
    with pytest.raises(Interrupted):
        activate(manager, new)
    result = tmp_path / "launch.json"
    env = {
        **os.environ,
        "HOME": str(manager.home),
        "XDG_CONFIG_HOME": str(manager.home / ".config"),
        "HALO_TEST_RESULT": str(result),
    }
    with manager.lock(staging=True), pytest.raises(managed.Busy):
        manager.launch([])
    assert manager.journal.exists()
    subprocess.run([manager.assets["launcher"]], env=env, check=True, timeout=10)
    expected = new if phase == "committed" else old
    assert not manager.journal.exists()
    assert manager.pointer("current") == expected
    assert json.loads(result.read_text())["schema"] == str(
        manager.release(expected) / "assets/schemas"
    )


def test_desktop_launch_failure_gets_a_private_bounded_notice(manager, monkeypatch):
    managed.json_write(manager.journal, {"unexpected": "sensitive"})
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(manager.root), "launch"])
    monkeypatch.setenv("DISPLAY", ":99")
    calls = []

    def notify(cmd, **kwargs):
        calls.append((cmd, kwargs))
        raise OSError("no notification service")

    monkeypatch.setattr(subprocess, "run", notify)
    with pytest.raises(SystemExit) as exc:
        managed.main()
    assert exc.value.code == 1 and manager.journal.exists()
    assert calls and "notify-send" in calls[0][0][0]
    for cmd, options in calls:
        assert "Halo" in " ".join(cmd) and "status" in " ".join(cmd)
        assert "sensitive" not in str(cmd) and str(manager.root) not in str(cmd)
        assert 0 < options["timeout"] <= 15


@pytest.mark.parametrize("asset", ["desktop", "launcher"])
def test_external_edit_is_named_and_backup_requires_opt_in(manager, repository, asset, monkeypatch):
    old, new = two_releases(manager, repository)
    path = manager.assets[asset]
    path.write_bytes(b"keep this exact edit")
    with pytest.raises(managed.InstallError) as error:
        activate(manager, new)
    assert str(path) in str(error.value) and "--backup-and-replace" in str(error.value)
    with manager.lock(), pytest.raises(managed.InstallError) as error:
        manager.uninstall()
    assert str(path) in str(error.value) and manager.pointer("current") == old
    monkeypatch.setattr(managed, "Manager", lambda root: manager)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "activate", new, "--backup-and-replace"])
    managed.main()
    assert manager.pointer("current") == new
    (backup,) = manager.root.glob("desktop-backup-*")
    assert backup.stat().st_mode & 0o077 == 0
    assert (backup / path.name).read_bytes() == b"keep this exact edit"
    assert path.read_bytes() != b"keep this exact edit"


def test_update_prunes_only_unchanged_old_versions_and_abandoned_stages(
    manager, repository, monkeypatch
):
    old, new = two_releases(manager, repository)
    untouched = manager.release(old)
    activate(manager, new)
    git(repository, "commit", "--allow-empty", "-qm", "Another update")
    with pytest.raises(managed.InstallError), manager.lock():
        manager.stage(repository, "missing")
    (stale,) = manager.root.glob("stage-*")
    unknown = manager.root / ("stage-" + "e" * 32)
    unknown.mkdir()
    (unknown / "private").touch()
    now = time.time()
    monkeypatch.setattr(managed.time, "time", lambda: now + 2 * 86400)
    monkeypatch.setattr(managed, "Manager", lambda root: manager)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "update", "--repository", str(repository)])
    managed.main()
    assert not untouched.exists() and not stale.exists()
    assert (unknown / "private").exists() and manager.pointer("previous") == new
    edited = manager.release(new) / "source/payload"
    edited.write_text("keep this edit")
    git(repository, "commit", "--allow-empty", "-qm", "Next update")
    managed.main()
    assert edited.read_text() == "keep this edit"
    leased = manager.release(manager.pointer("previous"))
    git(repository, "commit", "--allow-empty", "-qm", "Another release")
    with manager.lease(leased.name, shared=True):
        managed.main()
        assert leased.is_dir()


def test_uninstall_reports_retained_entries_even_without_a_manifest(
    manager, repository, monkeypatch, capsys
):
    retained = stage(manager, repository)
    monkeypatch.setattr(managed, "Manager", lambda root: manager)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "uninstall"])
    managed.main()
    result = capsys.readouterr().out
    assert "Removed 0" in result and retained in result
    activate(manager, retained)
    unknown = manager.root / "releases" / "ambiguous"
    unknown.mkdir()
    managed.main()
    result = capsys.readouterr().out
    assert "Removed 1" in result and unknown.name in result and unknown.exists()


def test_launcher_retries_a_transient_update_lock(manager, monkeypatch):
    lock = manager.lock()
    lock.__enter__()
    sleeps = []

    def release(delay):
        sleeps.append(delay)
        lock.__exit__(None, None, None)

    monkeypatch.setattr(time, "sleep", release)
    with manager._launch_lock():
        assert len(sleeps) == 1 and 0 < sleeps[0] < 1


def test_generated_launcher_reports_missing_system_python(
    manager, repository, monkeypatch, tmp_path
):
    name = stage(manager, repository)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing python"))
    activate(manager, name)
    launcher = manager.assets["launcher"]
    assert managed.launcher_managed_root(launcher) == manager.root
    tools = tmp_path / "bin"
    tools.mkdir()
    notify = tools / "notify-send"
    notify.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/notice"\n')
    notify.chmod(0o755)
    result = subprocess.run(
        [launcher],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "DISPLAY": ":99",
            "PATH": f"{tools}:{os.environ['PATH']}",
        },
        timeout=10,
        capture_output=True,
        text=True,
    )
    assert result.returncode and "Python" in result.stderr
    notice = (tmp_path / "notice").read_text()
    assert "Python" in notice and "update" in notice and str(tmp_path) not in notice


def test_stale_checkout_cleanup_requires_original_unmodified_tree(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    paths = [checkout / f".halo-install.stale00{i}" for i in range(4)]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now - 3 * 86400)
    for stage_dir in paths:
        (stage_dir / "candidate").mkdir(parents=True)
        (stage_dir / "candidate/pyvenv.cfg").write_text("installer")
        managed.mark_tree(stage_dir, "checkout")
    (paths[1] / "candidate/pyvenv.cfg").write_text("user edit")
    (paths[2] / "previous").mkdir()
    (paths[3] / "candidate/pyvenv.cfg").unlink()
    (paths[3] / "candidate/pyvenv.cfg").symlink_to(paths[1] / "candidate/pyvenv.cfg")
    managed.clean_stages(checkout, checkout=True)
    assert all(path.exists() for path in paths)
    monkeypatch.setattr(time, "time", lambda: now)
    managed.clean_stages(checkout, checkout=True)
    assert not paths[0].exists()
    assert all(path.exists() for path in paths[1:])


def test_generated_health_logs_and_cache_links_do_not_accumulate_inactive_versions(
    manager, repository, monkeypatch, tmp_path
):
    cache = tmp_path / "cached-package"
    cache.write_text("shared package")

    def build(release, **kwargs):
        fake_build(manager, release, **kwargs)
        os.link(cache, release / ".venv/package")

    def health(release):
        logs = release / "logs"
        logs.mkdir(exist_ok=True)
        (logs / str(len(list(logs.iterdir())))).touch()
        return fake_health(manager, release)

    monkeypatch.setattr(manager, "_build", build)
    monkeypatch.setattr(manager, "_health", health)
    first = stage(manager, repository)
    activate(manager, first)
    assert stage(manager, repository) == first
    activate(manager, first)
    for version in ("two", "three"):
        git(repository, "commit", "--allow-empty", "-qm", version)
        activate(manager, stage(manager, repository))
    assert manager.prune(automatic=True) == [first]
    assert cache.read_text() == "shared package"


def test_launch_reports_missing_release_python(manager, repository, monkeypatch):
    name = stage(manager, repository)
    activate(manager, name)
    (manager.release(name) / ".venv/bin/python").unlink()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(manager.root), "launch"])
    monkeypatch.setenv("DISPLAY", ":99")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    with pytest.raises(SystemExit):
        managed.main()
    assert calls and "Python" in str(calls[0]) and "update" in str(calls[0])


def test_interrupted_automatic_cleanup_preserves_later_user_changes(
    manager, repository, monkeypatch
):
    _, second = two_releases(manager, repository)
    activate(manager, second)
    git(repository, "commit", "--allow-empty", "-qm", "third")
    activate(manager, stage(manager, repository))

    def interrupt(point):
        if point == "cleanup-renamed":
            raise OSError("interrupted")

    monkeypatch.setattr(manager, "checkpoint", interrupt)
    with manager.lock(), pytest.raises(OSError, match="interrupted"):
        manager.prune(automatic=True)
    (pending,) = manager.root.glob("removing-*")
    user_file = pending / "user-file"
    user_file.write_text("retain")
    with manager.lock():
        manager.recover()
    assert not manager.cleanup.exists() and user_file.read_text() == "retain"


def test_checkout_reinstalls_discard_only_generated_bytecode(tmp_path):
    import py_compile

    checkout = tmp_path / "checkout"
    for version in range(3):
        stage_dir = checkout / f".halo-install.phase00{version}"
        candidate = stage_dir / "candidate"
        package = candidate / "lib" / "fixture"
        package.mkdir(parents=True)
        (candidate / "pyvenv.cfg").write_text("installer")
        (package / "module.py").write_text(f"VERSION = {version}\n")
        if version:
            py_compile.compile(str(package / "module.py"), doraise=True)
        managed.checkout_swap(checkout, stage_dir)
        managed.clean_stages(checkout, checkout=True, finished=stage_dir)
        assert not list(checkout.glob(".halo-install.*"))
        # A run can create a new directory or replace an existing .pyc file.
        live_module = checkout / ".venv/lib/fixture/module.py"
        assert Path(py_compile.compile(str(live_module), doraise=True)).is_file()


@pytest.mark.parametrize("edit", ["source", "notes", "link", "directory-mode", "managed"])
def test_checkout_cache_exception_does_not_hide_edits(tmp_path, edit):
    root = tmp_path / "tree"
    package = root / "lib/fixture"
    package.mkdir(parents=True)
    module = package / "module.py"
    module.write_text("initial")
    purpose = "activated" if edit == "managed" else "environment"
    managed.mark_tree(root, purpose)
    cache = package / "__pycache__"
    cache.mkdir()
    (cache / "module.pyc").write_bytes(b"generated")
    if edit == "source":
        module.write_text("changed")
    elif edit == "notes":
        (cache / "notes").write_text("keep")
    elif edit == "link":
        (cache / "link.pyc").symlink_to(module)
    elif edit == "directory-mode":
        package.chmod(package.stat().st_mode ^ 0o040)
    assert not managed._unchanged(root, purpose)


def test_unchanged_checkout_still_accepts_original_environment_stamp(tmp_path):
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/module.py").write_text("original")
    managed.json_write(
        tmp_path / managed._RECEIPT,
        {"created": time.time(), "purpose": "environment", "stamp": managed._tree_stamp(tmp_path)},
    )
    assert managed._unchanged(tmp_path, "environment")
    (tmp_path / "lib/module.py").write_text("edit")
    assert not managed._unchanged(tmp_path, "environment")
