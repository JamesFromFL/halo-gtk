"""A lightweight, incremental event model. GTK only builds rows near the viewport."""

from gi.repository import Gio, GObject, Gtk


class TimelineItem(GObject.Object):
    def __init__(self, event):
        super().__init__()
        self._event_data = event


class TimelineModel:
    def __init__(self):
        self.store = Gio.ListStore.new(TimelineItem)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self._items = []

    def update(self, events):
        # Events in a page are immutable after admission. Preserve identical
        # objects when appending and when one camera's retry interleaves rows.
        old = self._items
        prefix = 0
        while prefix < min(len(old), len(events)) and old[prefix]._event_data is events[prefix]:
            prefix += 1
        if prefix == len(old) == len(events):
            return
        retained = {id(item._event_data): item for item in old[prefix:]}
        tail = [retained.get(id(event)) or TimelineItem(event) for event in events[prefix:]]
        self._items = old[:prefix] + tail
        self.store.splice(prefix, len(old) - prefix, tail)

    def select(self, index):
        if 0 <= index < len(self._items):
            self.selection.set_selected(index)
            return self._items[index]
        return None
