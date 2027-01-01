"""Security checks for continuous-integration configuration."""

from __future__ import annotations

import re
import shlex
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from scripts.managed_install import UV_VERSION

from halo_gtk.sdk_compat import VALIDATED

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_USE = re.compile(r"^\s*-\s+uses:\s+\S+@(\S+)", re.MULTILINE)
FULL_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def test_ci_actions_are_pinned_and_workflow_permissions_are_read_only():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    revisions = ACTION_USE.findall(workflow)

    assert revisions
    assert all(FULL_COMMIT_SHA.fullmatch(revision) for revision in revisions)
    assert re.search(r"(?m)^permissions:\s*\n\s+contents:\s+read\s*$", workflow)


def test_dependabot_tracks_github_action_updates():
    config = (REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")

    assert "package-ecosystem: github-actions" in config
    assert "interval: monthly" in config


def test_release_toolchain_and_private_patch_dependencies_are_pinned():
    with (REPO_ROOT / "pyproject.toml").open("rb") as file:
        config = tomllib.load(file)

    assert config["project"]["requires-python"] == ">=3.11,<3.15"
    assert UV_VERSION in SpecifierSet(config["tool"]["uv"]["required-version"])
    locked = {
        p["name"]: p["version"]
        for p in tomllib.loads((REPO_ROOT / "uv.lock").read_text())["package"]
        if "version" in p
    }
    assert config["build-system"]["requires"] == ["hatchling==" + locked["hatchling"]]
    for package in ("ring-doorbell", "aiortc", "av"):
        assert f"{package}=={VALIDATED[package]}" in config["project"]["dependencies"]
        assert locked[package] == VALIDATED[package]


def _jobs(workflow):
    parts = re.split(r"^  ([\w-]+):[ \t]*$", workflow.partition("\njobs:")[2], flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _commands(job):
    for line in job.replace("\\\n", " ").splitlines():
        line = re.sub(r"^\s*(?:-\s*)?run:\s*", "", line)
        if line.strip().startswith(("uv ", "appstreamcli ", "/tmp/", ".venv/", "scripts/")):
            yield shlex.split(line, comments=True)


def _has_option(command, option, value):
    return f"{option}={value}" in command or (option, value) in zip(
        command, command[1:], strict=False
    )


def test_ci_checks_lock_freshness_and_the_installed_wheel():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    jobs = _jobs(workflow)
    required = {
        "lint",
        "native-desktop",
        "test",
        "package",
        "python-compatibility",
        "dependency-audit",
    }
    assert required <= jobs.keys()
    for name in required:
        job = jobs[name]
        assert "astral-sh/setup-uv@" in job
        versions = re.findall(r"^\s+version:\s*['\"]?([\d.]+)", job, re.M)
        assert versions == [UV_VERSION], name
        assert any(c[:2] == ["uv", "lock"] and "--check" in c for c in _commands(job)), name
    assert "scripts/ci_native_tests.sh" in jobs["native-desktop"]
    matrix = jobs["python-compatibility"]
    assert {"3.11", "3.14"} <= set(re.findall(r"3\.\d+", matrix))
    for test in ("ring_alarm_service", "inventory_privacy", "fcm_compat", "sdk_compat"):
        assert f"tests/test_{test}.py" in matrix
    package = list(_commands(jobs["package"]))
    assert any(
        c[:2] == ["uv", "build"]
        and _has_option(c, "--out-dir", "dist")
        and "--no-build-isolation" in c
        for c in package
    )
    assert any(
        c[:3] == ["uv", "pip", "install"]
        and _has_option(c, "--requirements", "/tmp/halo-runtime-requirements.txt")
        for c in package
    )
    checked = next(c for c in package if c[:3] == ["uv", "pip", "check"])
    python = checked[checked.index("--python") + 1]
    assert any(
        c[:2] == [python, "scripts/ci_import_check.py"]
        and "--installed" in c
        and _has_option(c, "--sdist", "dist/*.tar.gz")
        for c in package
    )
    assert any(c[:2] == ["appstreamcli", "validate"] and "--no-net" in c for c in package)
    assert [python, "scripts/ci_tray_smoke.py"] in package


def test_desktop_release_metadata_matches_package_identity():
    from halo_gtk import APP_ID

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    root = ET.parse(REPO_ROOT / "data" / f"{APP_ID}.metainfo.xml").getroot()
    assert root.findtext("id") == APP_ID
    assert root.findtext("launchable") == f"{APP_ID}.desktop"
    assert root.find("developer").get("id") == "io.github.jamesfromfl"
    release = root.find("releases/release")
    assert release.get("version") == project["version"]
    if ".dev" in project["version"]:
        assert release.get("type") == "development"
    assert release.find("description/p").text


def test_bundles_are_tested_and_saved_with_portable_checksums():
    for name in ["ci", "flatpak"]:
        workflow = (REPO_ROOT / f".github/workflows/{name}.yml").read_text()
        assert all(FULL_COMMIT_SHA.fullmatch(rev) for rev in ACTION_USE.findall(workflow))
        assert "tags: ['v*']" in workflow
        assert "sha256sum --check SHA256SUMS" in workflow
        assert "dist/SHA256SUMS" in workflow
        assert "dist/BUILD-INFO" in workflow
        assert "if-no-files-found: error" in workflow

    flatpak = (REPO_ROOT / ".github/workflows/flatpak.yml").read_text()
    assert flatpak.count("- 'src/**'") == 2
    assert "schedule:" in flatpak and "dbus-run-session" in flatpak
    assert "--bundle dist/Halo-x86_64.flatpak" in flatpak
    smoke = (REPO_ROOT / "scripts/ci_flatpak_smoke.sh").read_text()
    assert "scripts/ci_tray_smoke.py --flatpak" in smoke
    assert "_diagnostics_text().splitlines()" in smoke


def test_desktop_categories_match_the_camera_viewer():
    desktop_file = (REPO_ROOT / "data/io.github.JamesFromFL.HaloGtk.desktop").read_text(
        encoding="utf-8"
    )

    assert "Categories=AudioVideo;Video;" in desktop_file
    assert ";Security;" not in desktop_file


def test_build_toolchain_is_locked_to_hashed_wheels_before_any_source_build():
    records = tomllib.loads((REPO_ROOT / "uv.lock").read_text())["package"]
    packages = {record["name"]: record for record in records}
    build = packages["halo-gtk"]["metadata"]["requires-dev"]["build"]
    names = {entry["name"] for entry in build}
    assert {"hatchling", "editables", "setuptools"} <= names
    for entry in build:
        assert entry["specifier"] == "==" + packages[entry["name"]]["version"]
    pending = list(names)
    while pending:
        package = packages[pending.pop()]
        assert package["wheels"]
        assert all(
            re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"]) for wheel in package["wheels"]
        )
        for dep in package.get("dependencies", []):
            if dep["name"] not in names:
                names.add(dep["name"])
                pending.append(dep["name"])
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    for job in _jobs(workflow).values():
        commands = list(_commands(job))
        builds = [i for i, c in enumerate(commands) if "--no-build-isolation" in c]
        if builds:
            assert any(
                c[:2] == ["uv", "sync"]
                and "--no-build" in c
                and "--frozen" in c
                and _has_option(c, "--only-group", "build")
                for c in commands[: min(builds)]
            )


def test_weekly_ci_audit_covers_runtime_and_build_dependencies():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    dependabot = (REPO_ROOT / ".github/dependabot.yml").read_text()
    assert "interval: weekly" in dependabot.split("package-ecosystem: uv")[1]
    assert "schedule:" in workflow and re.search(
        r"""^\s*-\s+cron:\s*['"]\d+ +\d+ +\* +\* +[0-6]['"]""", workflow, re.M
    )
    jobs = _jobs(workflow)
    audit = jobs.pop("dependency-audit")
    assert any(
        c[:2] == ["uv", "export"] and _has_option(c, "--group", "build") and "--frozen" in c
        for c in _commands(audit)
    )
    skip_schedule = re.compile(
        r"""^\s*if:\s*(?:\$\{\{\s*)?github\.event_name\s*!=\s*['"]schedule['"]""", re.M
    )
    assert not skip_schedule.search(audit)
    assert all(skip_schedule.search(job) for job in jobs.values())


def test_equivalent_workflow_layout_and_reordered_build_options(tmp_path, monkeypatch):
    import sys

    root = tmp_path / ".github" / "workflows"
    root.mkdir(parents=True)
    path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    data = (
        path.read_text()
        .replace(
            "uv build --out-dir dist --no-build-isolation",
            "uv build --no-build-isolation --out-dir dist",
        )
        .replace(f'"{UV_VERSION}"', f"'{UV_VERSION}'")
        .replace("--out-dir dist", "--out-dir=dist")
        .replace("--group build", "--group=build")
        .replace('cron: "37 6 * * 2"', "cron: '37 6 * * 2'")
    )
    (root / "ci.yml").write_text(data)
    (root.parent / "dependabot.yml").write_bytes(
        (REPO_ROOT / ".github/dependabot.yml").read_bytes()
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    test_ci_checks_lock_freshness_and_the_installed_wheel()
    test_weekly_ci_audit_covers_runtime_and_build_dependencies()
    (root / "ci.yml").write_text(data.replace("uv lock --check", "uv lock", 1))
    with pytest.raises(AssertionError):
        test_ci_checks_lock_freshness_and_the_installed_wheel()
