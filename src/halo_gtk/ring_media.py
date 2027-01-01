"""Ring WebRTC media primitives used by the desktop live viewer.

The aiortc compatibility patches, ``MicrophoneTrack``, and frame/audio helpers
live here so ``live_stream.py`` can focus on GTK and stream lifecycle. Importing
this module applies the compatibility patches before a peer connection is created.

These patches are intentionally pinned to validated dependency versions; getting
them wrong makes some camera streams decode as garbage.
"""

from __future__ import annotations

import asyncio
import contextlib
import fractions
import functools
import inspect
import json
import logging
import threading
import time
from importlib import metadata as importlib_metadata

import gi

from halo_gtk.camera_privacy import privacy_time
from halo_gtk.sdk_compat import VALIDATED, Adapter, checked_adapter

gi.require_version("Gst", "1.0")

from aiortc.mediastreams import AudioStreamTrack, MediaStreamError  # noqa: E402
from av import AudioFrame  # noqa: E402
from gi.repository import Gst  # noqa: E402

_log = logging.getLogger(__name__)

_VALIDATED_INTERCOM_VIDEO_KINDS = frozenset({"stickup_cam_mini_v3"})
_SPEAKER_STATE_ATTRIBUTE = "_halo_camera_speaker_activated"


class RingSpeakerControlError(RuntimeError):
    """Raised when Halo cannot activate a Ring camera speaker."""


def supports_ring_camera_intercom(device) -> bool:
    """Return whether a camera exposes Halo's validated speaker contract."""
    try:
        version = importlib_metadata.version("ring-doorbell")
    except importlib_metadata.PackageNotFoundError:
        return False
    if version != VALIDATED["ring-doorbell"]:
        return False
    try:
        kind = getattr(device, "kind", None)
        if kind not in _VALIDATED_INTERCOM_VIDEO_KINDS and not device.has_capability("video"):
            return False
        return all(
            callable(getattr(device, attribute, None))
            for attribute in (
                "generate_async_webrtc_stream",
                "on_webrtc_candidate",
                "close_webrtc_stream",
                "get_ice_servers",
            )
        )
    except Exception:
        return False


async def activate_ring_camera_speaker(
    device,
    halo_session_id: str,
    *,
    timeout: float = 5.0,
) -> bool:
    """Activate the camera speaker once for a validated live-view session."""
    try:
        version = importlib_metadata.version("ring-doorbell")
    except importlib_metadata.PackageNotFoundError:
        version = "not-installed"
    if version != VALIDATED["ring-doorbell"]:
        raise RingSpeakerControlError(
            f"ring-doorbell {version} is not validated for camera speaker control"
        )

    streams = getattr(device, "_webrtc_streams", None)
    if not isinstance(streams, dict):
        raise RingSpeakerControlError("Ring camera WebRTC stream registry is unavailable")
    stream = streams.get(halo_session_id)
    if stream is None:
        raise RingSpeakerControlError("Ring camera WebRTC stream is unavailable")

    offered = getattr(stream, "_offered_event", None)
    answered = getattr(stream, "_sdp_answer_event", None)
    get_session_message = getattr(stream, "get_session_message", None)
    if (
        not callable(getattr(offered, "wait", None))
        or not callable(getattr(answered, "wait", None))
        or not callable(get_session_message)
    ):
        raise RingSpeakerControlError("Ring camera speaker signaling contract changed")

    try:
        async with asyncio.timeout(timeout):
            await offered.wait()
            await answered.wait()
            while getattr(stream, "session_id", None) is None:
                if not getattr(stream, "is_alive", False):
                    raise RingSpeakerControlError("Ring camera WebRTC stream closed")
                await asyncio.sleep(0.01)
    except TimeoutError as exc:
        raise RingSpeakerControlError("Ring camera speaker signaling timed out") from exc

    if not getattr(stream, "is_alive", False):
        raise RingSpeakerControlError("Ring camera WebRTC stream closed")
    if getattr(stream, _SPEAKER_STATE_ATTRIBUTE, False):
        return False

    websocket = getattr(stream, "websocket", None)
    send = getattr(websocket, "send", None)
    if not callable(send):
        raise RingSpeakerControlError("Ring camera WebRTC signaling socket is unavailable")
    message = get_session_message("camera_options", {"stealth_mode": False})
    try:
        await send(json.dumps(message, separators=(",", ":")))
    except Exception as exc:
        raise RingSpeakerControlError("Ring camera speaker command failed") from exc
    setattr(stream, _SPEAKER_STATE_ATTRIBUTE, True)
    return True


@checked_adapter(Adapter.CLOSE, "ring-doorbell")
def patch_ring_doorbell_webrtc_close() -> bool:
    """Prevent ring-doorbell's reader task from awaiting itself on a Ring close."""
    from ring_doorbell.webrtcstream import RingWebRtcStream

    if getattr(RingWebRtcStream, "_halo_reader_self_await_patch_applied", False):
        return True

    original_close = getattr(RingWebRtcStream, "_close", None)
    code = getattr(original_close, "__code__", None)
    names = set(getattr(code, "co_names", ()))
    varnames = tuple(getattr(code, "co_varnames", ()))
    required_names = {"_on_close_callback", "done", "read_task", "websocket"}
    if (
        not inspect.iscoroutinefunction(original_close)
        or code is None
        or code.co_kwonlyargcount != 1
        or not required_names.issubset(names)
        or varnames[:2] != ("self", "closed_by_self")
    ):
        return False

    @functools.wraps(original_close)
    async def _close_without_self_await(self, *, closed_by_self: bool) -> None:
        if getattr(self, "read_task", None) is asyncio.current_task():
            self.read_task = None
        await original_close(self, closed_by_self=closed_by_self)

    RingWebRtcStream._close = _close_without_self_await
    RingWebRtcStream._halo_reader_self_await_patch_applied = True
    _log.debug("Applied ring-doorbell WebRTC reader self-await patch")
    return True


@checked_adapter(Adapter.CODECS, "aiortc", "av")
def patch_aiortc_h264() -> bool:
    """Monkey-patch aiortc for H264 and RTP receiver compatibility with Ring cameras.

    Four patches are applied at module import time so they take effect before
    any RTCPeerConnection or H264Decoder is created.

    Patch 1 — Bounded H.264 assembly and keyframe recovery
        The stickup_cam_mini_v3 sends each IDR keyframe as 159 RTP packets:
        1 SPS + 1 PPS + 157 FU-A fragments at 1172 bytes each (~184 KB total).
        aiortc's video JitterBuffer has capacity=128.  When packet #128 arrives
        (still part of the IDR), delta >= capacity triggers smart_remove(1),
        which removes packets until the timestamp changes — but SPS, PPS, and
        all 157 IDR fragments share the same RTP timestamp, so smart_remove
        wipes the ENTIRE keyframe.  The decoder never receives SPS+PPS+IDR and
        every subsequent P-frame fails with AVERROR_INVALIDDATA. Allow up to
        1024 H.264 packets with separate limits for bytes, reordering time
        and pending frames. Accept complete marker-ended pictures immediately,
        reject incomplete fragments and request a clean keyframe after loss.
        Other video codecs retain aiortc's generic 512-slot buffer. Audio is
        unchanged.

    Patch 2 — SDP offer H264 codec variants
        Two additions to the CODECS["video"] list:
        a. packetization-mode=0 Baseline variants: aiortc only offers mode=1;
           cameras that answer with mode=0 cause is_codec_compatible() to return
           False, raising OperationError in setRemoteDescription().
        b. High Profile Level 5.0 (profile-level-id=640032): the stickup_cam_mini_v3
           streams High Profile H264 (profile_idc=100, confirmed from SPS bytes
           0x67 0x64 0x00 0x32 in the RTP stream) but Ring's SDP answers with
           Baseline (42001f) because our offer only lists Baseline.  Adding
           640032 lets Ring negotiate the correct profile so the SPS in the
           bitstream matches what was negotiated, eliminating the profile
           mismatch that causes decode errors after the buffer fix.

    Patch 3 — H264Decoder AV_CODEC_FLAG_OUTPUT_CORRUPT (0x8)
        Instructs FFmpeg to output error-concealed frames rather than silently
        dropping them, helping the stream stay visible through transient errors.

    Patch 4 — H264Decoder warning throttling
        aiortc logs every FFmpeg decode rejection at WARNING. With Ring streams,
        one lost/corrupt keyframe can make FFmpeg reject many dependent frames
        until the next clean keyframe. The stream recovers, so repeated warnings
        are not actionable in the terminal. We keep the failure count in debug
        logging instead of flooding stderr.
    """
    try:
        import av
        from aiortc.codecs import CODECS
        from aiortc.codecs import h264 as aiortc_h264
        from aiortc.codecs.h264 import H264Decoder
        from aiortc.rtcrtpparameters import RTCRtcpFeedback, RTCRtpCodecParameters

        from halo_gtk.receive_video import install_video_receiver_patch

        # Validate both decoder hooks before changing the receiver or SDP.
        init = getattr(H264Decoder.__init__, "__code__", None)
        decode = getattr(getattr(H264Decoder, "decode", None), "__code__", None)
        if (
            init is None
            or init.co_argcount != 1
            or "codec" not in init.co_names
            or decode is None
            or decode.co_argcount != 2
            or not {"Packet", "codec", "decode", "VIDEO_TIME_BASE"}.issubset(decode.co_names)
            or not isinstance(CODECS.get("video"), list)
            or not install_video_receiver_patch()
        ):
            return False

        # --- Patch 2: add H264 codec variants to the SDP offer ---
        existing_h264 = {
            (c.parameters.get("packetization-mode"), c.parameters.get("profile-level-id"))
            for c in CODECS["video"]
            if c.mimeType.lower() == "video/h264"
        }
        base_pt = max((c.payloadType for c in CODECS["video"]), default=102) + 1
        additions = [
            # packetization-mode=0 Baseline (cameras that negotiate mode=0)
            ("0", "42001f"),
            ("0", "42e01f"),
            # High Profile Level 5.0, both modes (stickup_cam_mini_v3 bitstream)
            ("1", "640032"),
            ("0", "640032"),
        ]
        for mode, profile in additions:
            if (mode, profile) not in existing_h264:
                CODECS["video"].append(
                    RTCRtpCodecParameters(
                        mimeType="video/H264",
                        clockRate=90000,
                        payloadType=base_pt,
                        rtcpFeedback=[
                            RTCRtcpFeedback(type="nack"),
                            RTCRtcpFeedback(type="nack", parameter="pli"),
                            RTCRtcpFeedback(type="goog-remb"),
                        ],
                        parameters={
                            "level-asymmetry-allowed": "1",
                            "packetization-mode": mode,
                            "profile-level-id": profile,
                        },
                    )
                )
                base_pt += 1
        _log.debug("Added H264 SDP variants (mode=0 Baseline, High Profile 640032)")

        # --- Patch 3: set AV_CODEC_FLAG_OUTPUT_CORRUPT on the H264Decoder ---
        if not getattr(H264Decoder, "_halo_output_corrupt_patch_applied", False):
            _orig_h264_init = H264Decoder.__init__

            def _permissive_init(self) -> None:
                _orig_h264_init(self)
                # AV_CODEC_FLAG_OUTPUT_CORRUPT (1 << 3): output frames even when
                # avcodec_send_packet() reports AVERROR_INVALIDDATA, using FFmpeg's
                # error concealment to keep the stream visible through transient errors.
                self.codec.flags |= 0x8  # AV_CODEC_FLAG_OUTPUT_CORRUPT

            H264Decoder.__init__ = _permissive_init
            H264Decoder._halo_output_corrupt_patch_applied = True
            _log.debug("Applied H264 decoder patch (AV_CODEC_FLAG_OUTPUT_CORRUPT)")

        if not getattr(H264Decoder, "_halo_quiet_decode_patch_applied", False):

            def _quiet_decode(self, encoded_frame):
                try:
                    packet = av.Packet(encoded_frame.data)
                    packet.pts = encoded_frame.timestamp
                    packet.time_base = aiortc_h264.VIDEO_TIME_BASE
                    return self.codec.decode(packet)
                except av.FFmpegError as exc:
                    now = time.monotonic()
                    count = getattr(self, "_halo_decode_error_count", 0) + 1
                    last_log = getattr(self, "_halo_decode_last_log", 0.0)
                    self._halo_decode_error_count = count
                    if now - last_log >= 30:
                        _log.debug(
                            "H264Decoder skipped corrupt frames; latest error after %d skips: %s",
                            count,
                            exc,
                        )
                        self._halo_decode_last_log = now
                        self._halo_decode_error_count = 0
                    return []

            H264Decoder.decode = _quiet_decode
            H264Decoder._halo_quiet_decode_patch_applied = True
            _log.debug("Applied H264 decoder warning throttle")

        return True
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


patch_aiortc_h264()
patch_ring_doorbell_webrtc_close()


MIC_SAMPLE_RATE = 48000
MIC_SAMPLES = 960  # 20 ms at 48 kHz — matches aiortc's AUDIO_PTIME
MIC_PULL_TIMEOUT_NS = 20 * Gst.MSECOND
MIC_FRAME_BYTES = MIC_SAMPLES * 2  # mono S16LE
MIC_BUFFER_BYTES = 4 * MIC_FRAME_BYTES
MIC_START_TIMEOUT = 3.0
MIC_STALL_TIMEOUT = 1.5


def gst_push_succeeded(result) -> bool:
    """Return True only while appsrc accepted the buffer."""
    return result == Gst.FlowReturn.OK


def retain_aiortc_connect_tasks(peer_connection, retain) -> None:
    """Retain aiortc's untracked private connection task for one peer."""
    for task in asyncio.all_tasks():
        if task.done():
            continue
        coro = task.get_coro()
        frame = getattr(coro, "cr_frame", None)
        code = getattr(coro, "cr_code", None)
        if (
            frame is not None
            and code is not None
            and code.co_name == "__connect"
            and frame.f_locals.get("self") is peer_connection
        ):
            retain(task, "aiortc connection")


def audio_frame_to_s16le_interleaved(frame) -> tuple[bytes, int, int, int]:
    """Return (raw bytes, channels, rate, samples) for a PyAV audio frame."""
    import numpy as np

    arr = frame.to_ndarray()
    channels = audio_frame_channels(frame, arr)
    samples = int(getattr(frame, "samples", 0) or 0)
    rate = int(getattr(frame, "sample_rate", 0) or MIC_SAMPLE_RATE)

    # PyAV planar audio is channels x samples.  GStreamer appsrc is simpler
    # and more reliable when we feed it interleaved S16LE.
    interleaved = arr.T.reshape(-1) if frame.format.is_planar else arr.reshape(-1)

    if interleaved.dtype.kind == "f":
        interleaved = np.clip(interleaved, -1.0, 1.0)
        interleaved = (interleaved * 32767).astype(np.int16)
    elif interleaved.dtype.kind in {"i", "u"}:
        bits = interleaved.dtype.itemsize * 8
        if interleaved.dtype.kind == "u":
            # PyAV's unsigned PCM format is u8: silence is 128, not zero.
            interleaved = interleaved.astype(np.int64) - (1 << (bits - 1))
        if bits > 16:
            interleaved = interleaved >> (bits - 16)
        elif bits < 16:
            interleaved = interleaved.astype(np.int16) << (16 - bits)

    # The GStreamer caps specify S16LE regardless of the host's byte order.
    interleaved = interleaved.astype("<i2", copy=False)

    if samples <= 0 and channels > 0:
        samples = max(1, interleaved.size // channels)
    return interleaved.tobytes(), channels, rate, samples


def audio_frame_channels(frame, arr) -> int:
    layout = getattr(frame, "layout", None)
    channels = getattr(layout, "channels", None)
    if channels is not None:
        try:
            return max(1, len(channels))
        except TypeError:
            pass
    if frame.format.is_planar and getattr(arr, "ndim", 0) >= 1:
        return max(1, int(arr.shape[0]))
    if getattr(arr, "ndim", 0) >= 2:
        return max(1, int(arr.shape[1]))
    return 1


_audio_workers = threading.BoundedSemaphore(8)


class AudioStartup:
    """Hand a started pipeline to one owner, or discard a late native result."""

    def __init__(self, description, *, allowed=lambda: True):
        self.deadline = privacy_time() + MIC_START_TIMEOUT
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._cancelled = False
        self._pipeline = None
        if not _audio_workers.acquire(blocking=False):
            raise RuntimeError("Audio startup busy")
        try:
            threading.Thread(
                target=self._start,
                args=(description, allowed),
                name="halo-audio-start",
                daemon=True,
            ).start()
        except Exception:
            _audio_workers.release()
            raise

    def _start(self, description, allowed):
        pipeline = None
        try:
            pipeline = Gst.parse_launch(description)
            if self._cancelled or self.expired or not allowed():
                return
            if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                return
            if not allowed():
                return
            with self._lock:
                if not self._cancelled and not self.expired:
                    self._pipeline, pipeline = pipeline, None
        except Exception as exc:
            _log.debug("Local audio startup failed (%s)", type(exc).__name__)
        finally:
            try:
                if pipeline is not None:
                    pipeline.set_state(Gst.State.NULL)
            finally:
                _audio_workers.release()
                self._ready.set()

    @property
    def expired(self):
        return privacy_time() >= self.deadline

    @property
    def pending(self):
        return not self._ready.is_set() and not self.expired and not self._cancelled

    def cancel(self):
        with self._lock:
            self._cancelled = True
            pipeline, self._pipeline = self._pipeline, None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)

    def claim(self):
        with self._lock:
            if self._pipeline is not None and not self.expired:
                pipeline, self._pipeline = self._pipeline, None
                return pipeline
        self.cancel()
        raise RuntimeError("Audio pipeline could not start")


class MicrophoneTrack(AudioStreamTrack):
    """AudioStreamTrack that captures from the system microphone via GStreamer pulsesrc.

    Sends silence (zeroed frames at 48 kHz mono) by default so the Opus encoder
    always receives valid, consistently-formatted frames.  Call start_capture() /
    stop_capture() from the asyncio event loop to toggle live mic input.
    """

    kind = "audio"

    def __init__(self, *, capture_allowed=None) -> None:
        super().__init__()
        self._capture_allowed = capture_allowed or (lambda: True)
        self._active = False
        self._mic_startup = None
        self._mic_pipeline: Gst.Pipeline | None = None
        self._mic_appsink: Gst.Element | None = None
        self._pending_pcm = bytearray()
        self._start: float | None = None
        self._timestamp: int = 0
        self._capture_monitor: asyncio.Task | None = None
        self._capture_deadline: float | None = None
        self._on_capture_ready = None
        self._on_capture_error = None

    def set_on_capture_ready(self, callback) -> None:
        """Observe the first complete frame from the input, including quiet PCM."""
        self._on_capture_ready = callback

    def set_on_capture_error(self, callback) -> None:
        """Observe lost local capture on the track's owning asyncio loop."""
        self._on_capture_error = callback

    async def start_capture(self) -> None:
        """Start the GStreamer pulsesrc pipeline and begin sending mic audio."""
        if not self._capture_allowed():
            raise RuntimeError("Ring privacy does not allow microphone capture")
        if self._active:
            return
        if self._mic_startup is not None:
            self._mic_startup.cancel()
        startup = self._mic_startup = AudioStartup(
            "pulsesrc blocksize=1920 "
            "! audioconvert "
            "! audioresample "
            "! capsfilter caps=audio/x-raw,format=S16LE,rate=48000,channels=1,layout=interleaved "
            "! appsink name=sink emit-signals=false max-buffers=4 drop=true",
            allowed=self._capture_allowed,
        )
        try:
            while startup.pending and self._capture_allowed():
                await asyncio.sleep(0.01)
            if not self._capture_allowed() or startup is not self._mic_startup:
                raise RuntimeError("Microphone startup withdrawn")
            pipeline = startup.claim()
        finally:
            startup.cancel()
            if self._mic_startup is startup:
                self._mic_startup = None
        try:
            appsink = pipeline.get_by_name("sink")
            if appsink is None:
                raise RuntimeError("Microphone pipeline did not provide an audio sink")
            if not self._capture_allowed():
                raise RuntimeError("Ring privacy changed during microphone startup")
        except BaseException:
            pipeline.set_state(Gst.State.NULL)
            raise
        self._mic_pipeline = pipeline
        self._mic_appsink = appsink
        self._active = True
        self._capture_deadline = startup.deadline
        self._capture_monitor = asyncio.create_task(self._watch_capture(pipeline))
        _log.debug("Waiting for microphone input")

    def _capture_expired(self) -> bool:
        return self._capture_deadline is not None and privacy_time() >= self._capture_deadline

    async def _capture_failed(self) -> None:
        callback = self._on_capture_error
        await self.stop_capture()
        if callback is not None:
            callback()

    async def _watch_capture(self, pipeline) -> None:
        """Poll without blocking or attaching a watch to GTK's other thread."""
        try:
            bus = pipeline.get_bus()
            while self._mic_pipeline is pipeline and self._active:
                if not self._capture_allowed():
                    await self.stop_capture()
                    return
                message = bus.timed_pop_filtered(0, Gst.MessageType.ERROR | Gst.MessageType.EOS)
                if message is not None or self._capture_expired():
                    await self._capture_failed()
                    return
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Failure to observe capture is itself a failure, not an on state.
            if self._mic_pipeline is pipeline:
                await self._capture_failed()

    async def stop_capture(self) -> None:
        """Stop mic capture and revert to silence."""
        self._active = False
        if self._mic_startup is not None:
            self._mic_startup.cancel()
            self._mic_startup = None
        self._capture_deadline = None
        self._on_capture_ready = self._on_capture_error = None
        self._pending_pcm.clear()
        pipeline = self._mic_pipeline
        self._mic_pipeline = None
        self._mic_appsink = None
        monitor = self._capture_monitor
        self._capture_monitor = None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)
        _log.debug("Microphone capture stopped")

    def _pull_sample_blocking(
        self, appsink: Gst.Element, timeout_ns=MIC_PULL_TIMEOUT_NS
    ) -> bytes | None:
        """Pull one buffer with a native timeout, intended for run_in_executor."""
        sample = appsink.emit("try-pull-sample", timeout_ns)
        if sample is None:
            return None
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            return bytes(memoryview(info.data)[-MIC_BUFFER_BYTES:])
        finally:
            buf.unmap(info)

    async def recv(self) -> AudioFrame:  # type: ignore[override]
        if self.readyState != "live":
            raise MediaStreamError

        # Pace output to a fixed 20 ms interval independent of mic availability.
        if self._start is None:
            self._start = time.monotonic()
            self._timestamp = 0
        else:
            self._timestamp += MIC_SAMPLES
            wait = self._start + (self._timestamp / MIC_SAMPLE_RATE) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

        frame = AudioFrame(format="s16", layout="mono", samples=MIC_SAMPLES)
        frame.sample_rate = MIC_SAMPLE_RATE
        frame.pts = self._timestamp
        frame.time_base = fractions.Fraction(1, MIC_SAMPLE_RATE)

        appsink = self._mic_appsink
        if self._active and appsink is not None and self._capture_allowed():
            loop = asyncio.get_running_loop()
            try:
                deadline = time.monotonic() + MIC_PULL_TIMEOUT_NS / Gst.SECOND
                while len(self._pending_pcm) < MIC_FRAME_BYTES:
                    remaining = int((deadline - time.monotonic()) * Gst.SECOND)
                    if remaining <= 0:
                        break
                    raw = await loop.run_in_executor(
                        None, self._pull_sample_blocking, appsink, remaining
                    )
                    if (
                        self._mic_appsink is not appsink
                        or not self._active
                        or self.readyState != "live"
                        or not self._capture_allowed()
                    ):
                        break
                    if not raw or len(raw) % 2:
                        break
                    self._pending_pcm.extend(raw)
                    if len(self._pending_pcm) > MIC_BUFFER_BYTES:
                        del self._pending_pcm[:-MIC_BUFFER_BYTES]
                if self._mic_appsink is appsink and self._capture_expired():
                    # A late buffer after suspend must not resurrect expired input.
                    await self._capture_failed()
                elif (
                    self._mic_appsink is appsink
                    and self._active
                    and self.readyState == "live"
                    and self._capture_allowed()
                    and len(self._pending_pcm) >= MIC_FRAME_BYTES
                ):
                    frame.planes[0].update(bytes(self._pending_pcm[:MIC_FRAME_BYTES]))
                    del self._pending_pcm[:MIC_FRAME_BYTES]
                    self._capture_deadline = privacy_time() + MIC_STALL_TIMEOUT
                    callback, self._on_capture_ready = self._on_capture_ready, None
                    if callback is not None:
                        callback()
                    return frame
            except Exception as exc:  # noqa: BLE001
                _log.debug("Mic pull error: %s", exc)
                if self._mic_appsink is appsink and self._active:
                    await self._capture_failed()

        if not self._capture_allowed():
            self._pending_pcm.clear()
        # Silence fallback — zeroed plane.
        for p in frame.planes:
            p.update(bytes(p.buffer_size))
        return frame
