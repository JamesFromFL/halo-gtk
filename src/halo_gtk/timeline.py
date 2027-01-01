"""A lightweight, incremental event model. GTK only builds rows near the viewport."""

from gi.repository import Gio, GObject, Gtk


class TimelineItem(GObject.Object):
    starts_day = GObject.Property(type=bool, default=False)
    current = GObject.Property(type=bool, default=False)

    def __init__(self, event):
        super().__init__()
        self._event_data = event


class TimelineModel:
    def __init__(self, *, day_key=None):
        self._day_key = day_key
        self.store = Gio.ListStore.new(TimelineItem)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self._items = []
        # Keyboard navigation can change GTK selection without opening a recording.
        self._current = None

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
        # Reused list items can acquire a new predecessor without a GTK rebind.
        if self._day_key is not None:
            previous = self._day_key(events[prefix - 1]) if prefix else None
            for index, item in enumerate(tail, prefix):
                current = self._day_key(item._event_data)
                item.starts_day = index == 0 or current != previous
                previous = current
        self._items = old[:prefix] + tail
        self.store.splice(prefix, len(old) - prefix, tail)
        if self._current is not None and self.current_index() is None:
            self.clear_current()

    def current_index(self):
        if self._current is not None:
            found, index = self.store.find(self._current)
            if found:
                return index
        return None

    def clear_current(self):
        if self._current is not None:
            self._current.current = False
            self._current = None
        self.selection.unselect_all()

    def select(self, index):
        if 0 <= index < len(self._items):
            item = self._items[index]
            if item is not self._current:
                if self._current is not None:
                    self._current.current = False
                self._current = item
                item.current = True
            self.selection.set_selected(index)
            return item
        return None
