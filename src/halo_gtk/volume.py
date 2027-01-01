"""Remember listening levels independently of intermediate GtkScale drag values."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402


class VolumeMemory:
    def __init__(self, scale: Gtk.Scale) -> None:
        self.level = 1.0
        self._adjusting = False
        pointer = Gtk.GestureClick(button=1)
        pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        pointer.connect("pressed", self._pressed)
        pointer.connect("released", self._released)
        # GtkRange can claim the sequence after our capture-phase press.
        pointer.connect("unpaired-release", self._released)
        pointer.connect("cancel", self._released)
        scale.add_controller(pointer)
        scale.connect("unmap", self.finish)

    def _pressed(self, gesture, *_args) -> None:
        self.finish(gesture.get_widget())
        self._adjusting = True

    def _released(self, gesture, *_args) -> None:
        self.finish(gesture.get_widget())

    def finish(self, scale: Gtk.Scale) -> None:
        self._adjusting = False
        self.changed(scale.get_value())

    def changed(self, value: float) -> None:
        if not self._adjusting and value > 0:
            self.level = value
