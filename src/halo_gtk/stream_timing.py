"""Opt-in, anonymous, bounded duration samples. No frames or device references."""

from __future__ import annotations

import math
import statistics
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

SAMPLE_LIMIT = 128
SESSION_LIMIT = 12
_SLOW_SECONDS = 0.1
_FIRST = "Admission to first video buffer"
_INTERVAL = "Interval between video buffers"


@dataclass
class _Session:
    number: int
    samples: dict = field(
        default_factory=lambda: {_FIRST: deque(maxlen=1), _INTERVAL: deque(maxlen=SAMPLE_LIMIT)}
    )
    pending: OrderedDict = field(default_factory=OrderedDict)
    slow: dict = field(default_factory=lambda: {"audio": 0, "video": 0})
    pressure: dict = field(default_factory=lambda: {"audio": 0, "video": 0})
    dropped: int = 0

    def record(self, label, duration):
        if duration is None or not math.isfinite(duration) or not 0 <= duration <= 3600:
            return
        if label not in self.samples:
            self.samples[label] = deque(maxlen=SAMPLE_LIMIT)
        self.samples[label].append(round(duration * 1000, 2))

    def summary(self):
        for label, samples in self.samples.items():
            prefix = f"Stream {self.number} · " if self.number else ""
            if not samples:
                yield f"{prefix}{label}: 0 samples"
                continue
            ordered = sorted(samples)
            p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
            unit = "sample" if len(ordered) == 1 else "samples"
            yield (
                f"{prefix}{label}: {len(ordered)} {unit}, "
                f"median {statistics.median(ordered):g} ms, p95 {p95:g} ms"
            )
        if self.number:
            yield f"Stream {self.number} · discarded decoded video frames: {self.dropped}"
            for kind in ("video", "audio"):
                yield (
                    f"Stream {self.number} · {kind} peak queued buffers: {self.pressure[kind]}, "
                    f"over 100 ms to sink: {self.slow[kind]}"
                )


class StreamTiming:
    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._enabled_at = None
        self._sessions = OrderedDict()
        self._number = 0

    @property
    def enabled(self):
        return self._enabled_at is not None

    def _reset(self, enabled):
        self._sessions.clear()
        self._number = 0
        self._enabled_at = self._clock() if enabled else None

    def set_enabled(self, enabled: bool):
        with self._lock:
            if self.enabled != enabled:
                self._reset(enabled)

    def clear(self):
        with self._lock:
            self._reset(self.enabled)

    def _session(self, key):
        if key not in self._sessions:
            if len(self._sessions) == SESSION_LIMIT:
                self._sessions.popitem(last=False)
            self._number += 1
            self._sessions[key] = _Session(self._number)
        self._sessions.move_to_end(key)
        return self._sessions[key]

    def video_buffer(self, admitted_at, previous_at, accepted_at, *, key=None):
        start = admitted_at if previous_at is None else previous_at
        with self._lock:
            if self._enabled_at is None or start < self._enabled_at:
                return
            self._session(key).record(
                _FIRST if previous_at is None else _INTERVAL, accepted_at - start
            )

    def backlog(self, key, dropped, delay_seconds=None, *, decoded_age_seconds=None):
        with self._lock:
            if self.enabled:
                session = self._session(key)
                session.dropped += dropped
                session.record("Event loop delay", delay_seconds)
                session.record("Decoded video queue age", decoded_age_seconds)

    def submitted(self, key, kind, pts, start, depth):
        with self._lock:
            if self._enabled_at is None or start < self._enabled_at:
                return
            session = self._session(key)
            session.pressure[kind] = max(depth, session.pressure[kind])
            session.pending[kind, pts] = start
            if len(session.pending) > SAMPLE_LIMIT:
                session.pending.popitem(last=False)

    def at_sink(self, key, kind, pts):
        now = self._clock()
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return
            start = session.pending.pop((kind, pts), None)
            if start is None:
                return
            elapsed = now - start
            session.record(f"{kind.capitalize()} receiver to sink", elapsed)
            if elapsed > _SLOW_SECONDS:
                session.slow[kind] += 1

    def summary(self) -> list[str]:
        with self._lock:
            if not self.enabled:
                return []
            rows = [f"Stream timing (most recent {SAMPLE_LIMIT} samples per metric):"]
            for session in self._sessions.values() or [_Session(0)]:
                rows.extend(session.summary())
            return rows


class SinkProbe:
    """Receiver-owned probe. Disabled instrumentation never reads buffer data."""

    def __init__(self, recorder, key, kind):
        self.recorder, self.key, self.kind = recorder, key, kind
        self._output = self._pad = self._probe = None

    def close(self):
        if self._probe:
            self._pad.remove_probe(self._probe)
        self._output = self._pad = self._probe = None

    def submit(self, pipeline, output, pts, start):
        if start is None:
            if self._output is not None:
                self.close()
            return
        if pipeline is None:
            return
        if output is not self._output:
            self.close()
            from gi.repository import Gst

            self._output = output
            sink = pipeline.get_by_name("vsink" if self.kind == "video" else "asink")
            if sink is None:
                return
            self._pad = sink.get_static_pad("sink")
            if self._pad is None:
                return
            recorder, key, kind = self.recorder, self.key, self.kind

            def received(_pad, info):
                buffer = info.get_buffer()
                if buffer is not None:
                    recorder.at_sink(key, kind, buffer.pts)
                return Gst.PadProbeReturn.OK

            self._probe = self._pad.add_probe(Gst.PadProbeType.BUFFER, received)
        if self._probe:
            depth = output.get_property("current-level-buffers")
            self.recorder.submitted(self.key, self.kind, pts, start, depth)


timings = StreamTiming()
