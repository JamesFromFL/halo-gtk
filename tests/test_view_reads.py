"""View jobs must never queue an unbounded refresh storm or publish after close."""

from types import SimpleNamespace

import pytest

from halo_gtk import view_reads
from halo_gtk.view_reads import LatestRead, ReadState


@pytest.fixture
def steps(monkeypatch):
    workers, ui = [], []

    def start(*, target, args, **_):
        return SimpleNamespace(start=lambda: workers.append(lambda: target(*args)))

    monkeypatch.setattr(view_reads.threading, "Thread", start)
    monkeypatch.setattr(view_reads.GLib, "idle_add", lambda cb, *args: ui.append(lambda: cb(*args)))
    return workers, ui


def test_latest_only_with_queued_delivery_and_close(steps):
    workers, ui = steps
    slot = LatestRead("test")
    received = []
    initial = slot.start(lambda _: 0, received.append)
    workers.pop()()
    for n in range(1, 100):
        slot.start(lambda _, n=n: n, received.append)
    assert not workers and len(ui) == 1 and initial.is_set()
    ui.pop()()
    assert len(workers) == 1 and not received
    workers.pop()()
    ui.pop()()
    assert len(received) == 1 and received[-1].value == 99
    slot.start(lambda _: 100, received.append)
    workers.pop()()
    slot.cancel()
    ui.pop()()
    assert len(received) == 1


@pytest.mark.parametrize(
    "failure, expected",
    [(PermissionError, ReadState.DENIED), (TimeoutError, ReadState.UNAVAILABLE)],
)
def test_only_sanitized_failures_return_to_the_view(steps, failure, expected, caplog):
    workers, ui = steps
    slot = LatestRead("test")
    received = []

    def failed(_):
        raise failure("private account data")

    slot.start(failed, received.append)
    workers.pop()()
    ui.pop()()
    assert received[0].state is expected
    assert "private account data" not in received[0].message + caplog.text
