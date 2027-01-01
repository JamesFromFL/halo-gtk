"""Security checks for continuous-integration configuration."""

from __future__ import annotations

import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_USE = re.compile(r"^\s*-\s+uses:\s+\S+@(\S+)", re.MULTILINE)
FULL_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def test_ci_actions_are_pinned_and_workflow_permissions_are_read_only():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    revisions = ACTION_USE.findall(workflow)

    assert revisions
    assert all(FULL_COMMIT_SHA.fullmatch(revision) for revision in revisions)
    assert "\npermissions:\n  contents: read\n" in workflow


def test_dependabot_tracks_github_action_updates():
    config = (REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")

    assert "package-ecosystem: github-actions" in config
    assert "interval: monthly" in config


def test_release_toolchain_and_private_patch_dependencies_are_pinned():
    with (REPO_ROOT / "pyproject.toml").open("rb") as file:
        config = tomllib.load(file)

    assert config["project"]["requires-python"] == ">=3.11,<3.15"
    assert config["tool"]["uv"]["required-version"] == ">=0.11.24,<1"
    assert config["build-system"]["requires"] == ["hatchling==1.31.0"]
    assert [
        dependency
        for dependency in config["project"]["dependencies"]
        if dependency.startswith("aiortc")
    ] == ["aiortc==1.15.0"]
    assert [
        dependency
        for dependency in config["project"]["dependencies"]
        if dependency.startswith("av")
    ] == ["av==17.1.0"]


def test_ci_checks_lock_freshness_and_the_installed_wheel():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    setup_count = workflow.count("uses: astral-sh/setup-uv@")

    assert setup_count == 6
    assert "scripts/ci_native_tests.sh" in workflow
    assert 'python: ["3.11", "3.14"]' in workflow
    assert workflow.count('version: "0.11.24"') == setup_count
    assert workflow.count("uv lock --check") == setup_count
    assert "uv build --out-dir dist" in workflow
    assert "--requirements /tmp/halo-runtime-requirements.txt" in workflow
    assert "uv pip check --python /tmp/halo-artifact-venv/bin/python" in workflow
    assert "scripts/ci_import_check.py --installed" in workflow
    assert "--sdist dist/*.tar.gz" in workflow
    assert "appstreamcli validate --no-net" in workflow
    assert "tests/test_ring_alarm_service.py" in workflow
    assert "tests/test_inventory_privacy.py" in workflow
    assert "tests/test_fcm_compat.py" in workflow
    assert "tests/test_sdk_compat.py" in workflow
    assert "/tmp/halo-artifact-venv/bin/python scripts/ci_tray_smoke.py" in workflow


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
    assert "uv sync --frozen --only-group build --no-build" in workflow
    assert "uv build --out-dir dist --no-build-isolation" in workflow


def test_weekly_ci_audit_covers_runtime_and_build_dependencies():
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    dependabot = (REPO_ROOT / ".github/dependabot.yml").read_text()
    assert "interval: weekly" in dependabot.split("package-ecosystem: uv")[1]
    assert "schedule:" in workflow and re.search(r'cron: "[0-9]+ [0-9]+ \* \* [0-6]"', workflow)
    audit = workflow.split("  dependency-audit:")[1].split("\n  test:")[0]
    assert "--group build" in audit
    assert "github.event_name != 'schedule'" not in audit
    assert workflow.count("github.event_name != 'schedule'") == 5
