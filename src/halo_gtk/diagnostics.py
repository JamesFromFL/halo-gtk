"""Diagnostic export helpers."""

from __future__ import annotations

import logging
import os
import platform
import re
import tempfile
import zipfile
from collections import Counter
from contextlib import suppress
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

from halo_gtk import APP_ID, APP_VERSION, privacy
from halo_gtk.build_info import build_metadata
from halo_gtk.sdk_compat import VALIDATED, adapter_health
from halo_gtk.stream_timing import timings

_LOG_LEVEL = re.compile(rb"^\d{4}-\d\d-\d\d \S+ \S+ (DEBUG|INFO|WARNING|ERROR|CRITICAL) ", re.M)


def export_debug_logs(destination: Path, *, include_counts: bool = False) -> Path:
    """Publish only the chosen filename. Never export arbitrary log messages."""
    if destination.suffix.lower() != ".zip":
        raise ValueError("Choose a filename ending in .zip")
    destination.parent.mkdir(parents=True, exist_ok=True)
    report = _diagnostics_text()
    if include_counts:
        counts = Counter()
        _flush_log_handlers()
        for path in privacy.STATE_DIR.glob(privacy.LOG_GLOB):
            if privacy.is_halo_log(path) and path.is_file() and not path.is_symlink():
                try:
                    with path.open("rb") as stream:
                        counts.update(_LOG_LEVEL.findall(stream.read(1_000_000)))
                except FileNotFoundError:
                    continue  # Rotated since enumeration.
        report += "\nLog entries by severity\n"
        report += "".join(f"{level.decode()}: {counts[level]}\n" for level in sorted(counts))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".diagnostics-", delete=False
        ) as output:
            temporary = Path(output.name)
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("diagnostics.txt", report)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination


def _flush_log_handlers() -> None:
    for handler in logging.getLogger().handlers:
        with suppress(Exception):
            handler.flush()


def _runtime_versions():
    versions = {}
    for distribution in VALIDATED:
        label = "PyAV" if distribution == "av" else distribution
        try:
            value = metadata.version(distribution)
        except metadata.PackageNotFoundError:
            value = ""
        versions[label] = (
            value
            if re.fullmatch(r"[0-9]+(?:[.][0-9]+){1,3}(?:(?:a|b|rc)[0-9]+)?", value)
            else "unavailable"
        )
    import gi

    try:
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        versions["GTK"] = ".".join(
            str(x)
            for x in (Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version())
        )
    except (ImportError, ValueError):
        versions["GTK"] = "unavailable"
    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        versions["GStreamer"] = ".".join(str(x) for x in Gst.version()[:3])
    except (ImportError, ValueError):
        versions["GStreamer"] = "unavailable"
    return versions


def _diagnostics_text() -> str:
    lines = [
        f"Application ID: {APP_ID}",
        f"Application version: {APP_VERSION}",
        *(f"{key}: {value}" for key, value in build_metadata().items()),
        *(f"{key}: {value}" for key, value in _runtime_versions().items()),
        *(f"Adapter {key}: {value}" for key, value in adapter_health().items()),
        *timings.summary(),
        f"Generated: {datetime.now(tz=UTC).isoformat()}",
        f"Python: {platform.python_version()}",
        f"Platform: {platform.platform()}",
        "",
        "Log messages and camera names are excluded.",
    ]
    return "\n".join(lines) + "\n"
