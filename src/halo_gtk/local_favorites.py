"""Explicit local-only playback, separate from each Ring account's Activity."""

from __future__ import annotations

import threading

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from halo_gtk import favorites  # noqa: E402
from halo_gtk.recording_player import RecordingPlayer  # noqa: E402


class LocalFavoritesDialog(Adw.Dialog):
    def __init__(self):
        super().__init__(title="Local Favorites", content_width=720, content_height=540)
        self._closed = self._copying = False
        self._clips = []
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        self.set_child(toolbar)
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_start=12,
            margin_end=12,
            margin_bottom=12,
        )
        toolbar.set_content(box)
        self._picker = Gtk.DropDown(enable_search=True, sensitive=False)
        self._picker.connect("notify::selected", self._changed)
        box.append(self._picker)
        self._player = RecordingPlayer(on_retry=self._play)
        box.append(self._player)
        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        self._play_button = Gtk.Button(label="Play", sensitive=False)
        self._copy = Gtk.Button(label="Copy to Favorites…", sensitive=False)
        self._play_button.connect("clicked", self._play)
        self._copy.connect("clicked", self._confirm_copy)
        buttons.append(self._play_button)
        buttons.append(self._copy)
        box.append(buttons)
        self._status = Gtk.Label(label="Looking for local recordings…", wrap=True)
        box.append(self._status)
        self.connect("closed", self._close)
        self.connect("unmap", lambda *_: self._player.deactivate())
        threading.Thread(target=self._scan, name="halo-local-clips", daemon=True).start()

    def _close(self, *_):
        self._closed = True
        self._player.deactivate()

    def _scan(self):
        try:
            clips = favorites.local_clips()
        except OSError:
            clips = None
        GLib.idle_add(self._loaded, clips)

    def _loaded(self, clips):
        if self._closed:
            return
        if not clips:
            self._status.set_text(
                "No local clips found." if clips == [] else "Could not read local clips."
            )
            return
        self._clips = [path for _, path in clips]
        labels = [f"{label} · {path.name}" for label, path in clips]
        self._picker.set_model(Gtk.StringList.new(labels))
        self._picker.set_sensitive(True)
        self._changed()

    def _selection(self):
        index = self._picker.get_selected()
        return self._clips[index] if index < len(self._clips) else None

    def _changed(self, *_):
        self._player.stop()
        clip = self._selection()
        self._play_button.set_sensitive(clip is not None)
        if not self._copying:
            target = favorites.archive_directory()
            self._copy.set_sensitive(bool(clip and target and clip.parent.parent != target))
            self._status.set_text(
                "Clips stay on this desktop."
                if target
                else "Sign in to copy a clip into your Favorites."
            )

    def _play(self, *_):
        if self._closed or (clip := self._selection()) is None:
            return
        try:
            self._player.load_file(favorites.local_clip(clip))
        except OSError:
            self._status.set_text("This local clip is unavailable.")

    def _confirm_copy(self, *_):
        target = favorites.archive_directory()
        clip = self._selection()
        if not clip or not target or clip.parent.parent == target:
            return
        dialog = Adw.AlertDialog(
            heading="Copy this clip into the signed-in account's Favorites?",
            body="This adds a local copy and its available details to Activity. "
            "The original stays in place. Nothing is uploaded to Ring.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("copy", "Copy")
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._confirmed, clip, target)
        dialog.present(self)

    def _confirmed(self, _dialog, response, clip, target):
        if not self._closed and response == "copy" and target == favorites.archive_directory():
            self._start_copy(clip, target)

    def _start_copy(self, clip, target):
        self._copying = True
        self._copy.set_sensitive(False)
        self._picker.set_sensitive(False)
        self._status.set_text("Copying…")

        def copy():
            try:
                favorites.copy_local_clip(clip, target)
            except FileExistsError:
                message = "This clip or its filename is already in Favorites."
            except OSError:
                message = "Could not copy this clip. Check the archive and free space."
            else:
                message = "Copied to Favorites."
                favorites.request_reconcile(force=True)
            GLib.idle_add(self._finished, target, message)

        threading.Thread(target=copy, name="halo-copy-local-clip", daemon=True).start()

    def _finished(self, target, message):
        if self._closed:
            return
        if favorites.archive_directory() != target:
            self.close()
        else:
            self._copying = False
            self._picker.set_sensitive(True)
            self._status.set_text(message)
            self._copy.set_sensitive(True)
