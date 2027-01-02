"""Single-device Windows WASAPI Loopback recorder with silent keepalive.

Features:
- Dynamically resolves virtual playback & loopback endpoints by substring match
  (Priority 1: Steam Streaming Speakers; Priority 2: 网易虚拟音频设备).
- Uses pycaw to prefer an active, unmuted, idle virtual endpoint (zero crosstalk).
- Opens a zero-amplitude keepalive render stream on the same virtual endpoint so
  WASAPI loopback callbacks never starve during buffering or pauses.
- Streams raw s16le PCM straight into ffmpeg stdin (16 kHz mono 64 kbps MP3),
  keeping RAM usage constant even for multi-hour lectures.
- Fail-loud 5-second silence guard when playback_active is True.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import time
import warnings
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pyaudiowpatch as pyaudio

# Priority order based on empirical SNR/latency benchmarks on Windows 11.
# Supports Steam/NetEase out of the box plus optional VB-Cable / VoiceMeeter virtual devices.
VIRTUAL_SINK_PRIORITIES: list[tuple[str, str]] = [
    ("Steam Streaming Speakers", "扬声器 (Steam Streaming Speakers)"),
    ("网易虚拟音频设备", "扬声器 (网易虚拟音频设备)"),
    ("CABLE Input", "CABLE Input (VB-Audio Virtual Cable)"),
    ("CABLE-A Input", "CABLE-A Input (VB-Audio Cable A)"),
    ("CABLE-B Input", "CABLE-B Input (VB-Audio Cable B)"),
    ("CABLE-C Input", "CABLE-C Input (VB-Audio Cable C)"),
    ("CABLE-D Input", "CABLE-D Input (VB-Audio Cable D)"),
    ("Hi-Fi Cable Input", "Hi-Fi Cable Input (VB-Audio Hi-Fi Cable)"),
    ("VoiceMeeter Aux Input", "VoiceMeeter Aux Input (VB-Audio VoiceMeeter AUX VAIO)"),
    ("VoiceMeeter VAIO3 Input", "VoiceMeeter VAIO3 Input (VB-Audio VoiceMeeter VAIO3)"),
    ("VoiceMeeter Input", "VoiceMeeter Input (VB-Audio VoiceMeeter VAIO)"),
    ("Virtual Audio Cable", "Line 1 (Virtual Audio Cable)"),
]


@dataclass
class VirtualSinkInfo:
    keyword: str
    sink_label: str
    render_index: int
    render_name: str
    loopback_index: int
    loopback_name: str
    sample_rate: int
    channels: int
    active: bool = True
    muted: bool = False
    peak: float = 0.0
    idle: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _probe_endpoint_states_pycaw() -> dict[str, dict[str, Any]]:
    """Query active render endpoint state/mute/peak via pycaw (isolated helper).

    Never import or call `soundcard` in the same thread as `pycaw`.
    """
    states: dict[str, dict[str, Any]] = {}
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import (
            AudioUtilities,
            IAudioEndpointVolume,
            IAudioMeterInformation,
        )

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*COMError.*", category=UserWarning)
            warnings.simplefilter("ignore", UserWarning)
            for dev in AudioUtilities.GetAllDevices():
                try:
                    if not dev.id.startswith("{0.0.0."):
                        continue
                    is_active = dev.state.name == "Active"
                    peak = 0.0
                    muted = False
                    if is_active:
                        try:
                            meter = dev._dev.Activate(
                                IAudioMeterInformation._iid_, CLSCTX_ALL, None
                            ).QueryInterface(IAudioMeterInformation)
                            peak = float(meter.GetPeakValue())
                        except Exception:
                            peak = 0.0
                        try:
                            vol = dev._dev.Activate(
                                IAudioEndpointVolume._iid_, CLSCTX_ALL, None
                            ).QueryInterface(IAudioEndpointVolume)
                            muted = bool(vol.GetMute())
                        except Exception:
                            muted = False
                    states[dev.FriendlyName] = {
                        "active": is_active,
                        "muted": muted,
                        "peak": peak,
                    }
                except Exception:
                    continue
    except Exception:
        pass
    return states


def list_virtual_sinks() -> list[VirtualSinkInfo]:
    """List supported virtual audio render+loopback pairs in priority order."""
    ep_states = _probe_endpoint_states_pycaw()
    results: list[VirtualSinkInfo] = []
    with pyaudio.PyAudio() as p:
        wasapi_idx = p.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
        devices = [
            (i, p.get_device_info_by_index(i))
            for i in range(p.get_device_count())
        ]
        seen_render_indices: set[int] = set()
        for kw, default_label in VIRTUAL_SINK_PRIORITIES:
            kw_low = kw.lower()
            render = next(
                (
                    (i, d)
                    for i, d in devices
                    if i not in seen_render_indices
                    and d["hostApi"] == wasapi_idx
                    and not d.get("isLoopbackDevice", False)
                    and d["maxOutputChannels"] >= 2
                    and kw_low in d["name"].lower()
                ),
                None,
            )
            if not render:
                continue
            r_idx, r_dev = render
            loopback = next(
                (
                    (i, d)
                    for i, d in devices
                    if d["hostApi"] == wasapi_idx
                    and d.get("isLoopbackDevice", False)
                    and (r_dev["name"].lower() in d["name"].lower() or kw_low in d["name"].lower())
                ),
                None,
            )
            if not loopback:
                continue
            seen_render_indices.add(r_idx)
            l_idx, l_dev = loopback
            st = ep_states.get(r_dev["name"], {})
            active = bool(st.get("active", True))
            muted = bool(st.get("muted", False))
            peak = float(st.get("peak", 0.0))
            rate = int(l_dev["defaultSampleRate"])
            channels = max(1, int(l_dev["maxInputChannels"]))
            results.append(
                VirtualSinkInfo(
                    keyword=kw,
                    sink_label=r_dev["name"] or default_label,
                    render_index=r_idx,
                    render_name=r_dev["name"],
                    loopback_index=l_idx,
                    loopback_name=l_dev["name"],
                    sample_rate=rate,
                    channels=channels,
                    active=active,
                    muted=muted,
                    peak=peak,
                    idle=active and (not muted) and (peak < 1e-4),
                )
            )
    return results


def pick_idle_virtual_sink(
    preferred_keyword: str | None = None,
    reuse_label: str | None = None,
    strict: bool = False,
) -> VirtualSinkInfo:
    """Choose the highest-priority active, unmuted, idle virtual audio sink.

    If `reuse_label` is provided (from the dedicated browser's already-bound
    `setSinkId` target), prefer reusing that sink while active & unmuted so
    our own browser isn't falsely demoted when already outputting audio.
    When `strict=True` and `preferred_keyword` is set, refuses to fall back to
    a different sink if the requested sink is missing, ambiguous, or muted.
    """
    sinks = list_virtual_sinks()
    if not sinks:
        raise RuntimeError(
            "No supported virtual audio loopback device found "
            "(expected 'Steam Streaming Speakers' or '网易虚拟音频设备')."
        )
    if preferred_keyword:
        pk = preferred_keyword.lower().strip()
        active_sinks = [s for s in sinks if s.active and not s.muted]
        exact = [s for s in active_sinks if s.sink_label.lower() == pk]
        if exact:
            return exact[0]
        matched = [
            s for s in (active_sinks if strict else sinks)
            if pk in s.sink_label.lower() or pk in s.keyword.lower()
        ]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            if strict:
                raise RuntimeError(
                    f"Ambiguous virtual sink keyword {preferred_keyword!r}: "
                    f"{[m.sink_label for m in matched]}"
                )
            return matched[0]
        if strict:
            raise RuntimeError(
                f"Requested virtual sink {preferred_keyword!r} is missing, inactive, or muted."
            )
    if reuse_label:
        rl = reuse_label.lower()
        reused = [
            s
            for s in sinks
            if s.active
            and not s.muted
            and (
                rl == s.sink_label.lower()
                or s.keyword.lower() in rl
                or rl in s.sink_label.lower()
            )
        ]
        if reused:
            return reused[0]
    for s in sinks:
        if s.idle:
            return s
    for s in sinks:
        if s.active and not s.muted:
            return s
    return sinks[0]


class VirtualLoopbackRecorder:
    """Streams single-device WASAPI loopback PCM directly into ffmpeg MP3 encoder."""

    def __init__(
        self,
        out_mp3_path: str | os.PathLike[str],
        sink: VirtualSinkInfo | None = None,
        silence_guard_seconds: float = 5.0,
        silence_rms_threshold: float = 5.0,
        bitrate: str = "64k",
        out_sample_rate: int = 16000,
    ):
        self.out_mp3_path = str(out_mp3_path)
        self.sink = sink or pick_idle_virtual_sink()
        self.silence_guard_seconds = silence_guard_seconds
        self.silence_rms_threshold = silence_rms_threshold
        self.bitrate = bitrate
        self.out_sample_rate = out_sample_rate

        self._ffmpeg_bin = shutil.which("ffmpeg")
        if not self._ffmpeg_bin:
            raise RuntimeError("ffmpeg executable not found in PATH.")

        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=500)
        self._pa: pyaudio.PyAudio | None = None
        self._ka_stream = None
        self._lb_stream = None
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._writer_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_buf = bytearray()
        self._stderr_cap = 65536
        self._running = False
        self._lock = threading.Lock()

        self._playback_active = False
        self._silent_since: float | None = None
        self._silent_start_audio_s: float | None = None
        self._silence_alert = False
        self._silence_alert_logged = False
        self._silence_spans: list[dict[str, float]] = []

        self._total_frames = 0
        self._dropped_chunks = 0
        self._dropped_frames = 0
        self._drop_streak = 0
        self._max_drop_streak = 0
        self._input_overflow_count = 0
        self._drain_timeout = False
        self._ffmpeg_returncode: int | None = None
        self._rms_sum = 0.0
        self._rms_count = 0
        self._max_rms = 0.0
        self._recent_rms = 0.0
        self._start_monotonic = 0.0
        self._stop_monotonic = 0.0
        self._writer_error: str | None = None

    def _close_open_silence_span_locked(self, end_audio_s: float) -> None:
        if self._silent_since is not None and self._silent_start_audio_s is not None:
            dur_s = max(0.0, end_audio_s - self._silent_start_audio_s)
            if dur_s >= self.silence_guard_seconds:
                self._silence_spans.append(
                    {
                        "audio_start_s": round(self._silent_start_audio_s, 3),
                        "audio_end_s": round(end_audio_s, 3),
                        "duration_s": round(dur_s, 3),
                    }
                )
        self._silent_since = None
        self._silent_start_audio_s = None

    def set_playback_active(self, active: bool) -> None:
        with self._lock:
            cur_audio_s = (
                self._total_frames / float(self.sink.sample_rate)
                if self.sink.sample_rate
                else 0.0
            )
            if active and not self._playback_active:
                self._silent_since = time.monotonic()
                self._silent_start_audio_s = cur_audio_s
            elif not active:
                self._close_open_silence_span_locked(cur_audio_s)
            self._playback_active = active

    def get_live_stats(self) -> dict[str, Any]:
        with self._lock:
            elapsed = (
                (self._stop_monotonic or time.monotonic()) - self._start_monotonic
                if self._start_monotonic
                else 0.0
            )
            audio_sec = (
                self._total_frames / float(self.sink.sample_rate)
                if self.sink.sample_rate
                else 0.0
            )
            dropped_sec = (
                self._dropped_frames / float(self.sink.sample_rate)
                if self.sink.sample_rate
                else 0.0
            )
            mean_rms = self._rms_sum / self._rms_count if self._rms_count else 0.0
            return {
                "sink_label": self.sink.sink_label,
                "loopback_index": self.sink.loopback_index,
                "render_index": self.sink.render_index,
                "sample_rate": self.sink.sample_rate,
                "channels": self.sink.channels,
                "wall_sec": round(elapsed, 3),
                "audio_sec": round(audio_sec, 3),
                "mean_rms": round(mean_rms, 2),
                "max_rms": round(self._max_rms, 2),
                "recent_rms": round(self._recent_rms, 2),
                "silence_alert": self._silence_alert,
                "silence_spans": list(self._silence_spans),
                "dropped_chunks": self._dropped_chunks,
                "dropped_frames": self._dropped_frames,
                "dropped_sec": round(dropped_sec, 3),
                "max_drop_streak": self._max_drop_streak,
                "input_overflow_count": self._input_overflow_count,
                "drain_timeout": self._drain_timeout,
                "ffmpeg_returncode": self._ffmpeg_returncode,
                "writer_error": self._writer_error,
                "running": self._running,
            }

    def start(self) -> None:
        if self._running:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.out_mp3_path)), exist_ok=True)
        cmd = [
            self._ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(self.sink.sample_rate),
            "-ac",
            str(self.sink.channels),
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            str(self.out_sample_rate),
            "-b:a",
            self.bitrate,
            self.out_mp3_path,
        ]
        self._ffmpeg_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        self._pa = pyaudio.PyAudio()
        channels = self.sink.channels
        rate = self.sink.sample_rate
        bytes_per_frame = channels * 2  # paInt16

        def keepalive_cb(in_data, frame_count, time_info, status):
            return (b"\x00" * (frame_count * bytes_per_frame), pyaudio.paContinue)

        def loopback_cb(in_data, frame_count, time_info, status):
            if status and (status & getattr(pyaudio, "paInputOverflow", 0)):
                self._input_overflow_count += 1
            if in_data:
                try:
                    self._queue.put_nowait(in_data)
                    self._drop_streak = 0
                except queue.Full:
                    self._dropped_chunks += 1
                    self._dropped_frames += int(frame_count)
                    self._drop_streak += 1
                    if self._drop_streak > self._max_drop_streak:
                        self._max_drop_streak = self._drop_streak
            return (None, pyaudio.paContinue)

        self._running = True
        self._start_monotonic = time.monotonic()
        self._stop_monotonic = 0.0

        self._stderr_thread = threading.Thread(target=self._stderr_drain_loop, daemon=True)
        self._stderr_thread.start()
        self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._writer_thread.start()

        try:
            self._ka_stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                frames_per_buffer=2048,
                output=True,
                output_device_index=self.sink.render_index,
                stream_callback=keepalive_cb,
            )
            self._lb_stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                frames_per_buffer=2048,
                input=True,
                input_device_index=self.sink.loopback_index,
                stream_callback=loopback_cb,
            )
            self._ka_stream.start_stream()
            self._lb_stream.start_stream()
        except Exception:
            self.stop()
            raise

    def _stderr_drain_loop(self) -> None:
        proc = self._ffmpeg_proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                with self._lock:
                    remain = self._stderr_cap - len(self._stderr_buf)
                    if remain > 0:
                        self._stderr_buf.extend(chunk[:remain])
        except Exception:
            pass

    def _writer_loop(self) -> None:
        channels = self.sink.channels
        bytes_per_frame = channels * 2
        if self._ffmpeg_proc is None or self._ffmpeg_proc.stdin is None:
            raise RuntimeError("FFmpeg stdin pipe unavailable")
        stdin = self._ffmpeg_proc.stdin
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            try:
                stdin.write(chunk)
            except Exception as exc:
                with self._lock:
                    self._writer_error = str(exc)
                break

            arr = np.frombuffer(chunk, dtype=np.int16)
            if arr.size:
                rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)))
            else:
                rms = 0.0
            frames = len(chunk) // bytes_per_frame
            now = time.monotonic()
            should_log = False
            with self._lock:
                self._total_frames += frames
                cur_audio_s = (
                    self._total_frames / float(self.sink.sample_rate)
                    if self.sink.sample_rate
                    else 0.0
                )
                self._rms_sum += rms
                self._rms_count += 1
                self._recent_rms = rms
                if rms > self._max_rms:
                    self._max_rms = rms
                if self._playback_active:
                    if rms < self.silence_rms_threshold:
                        if self._silent_since is None:
                            self._silent_since = now
                            self._silent_start_audio_s = cur_audio_s
                        elif (
                            not self._silence_alert
                            and (now - self._silent_since) >= self.silence_guard_seconds
                        ):
                            self._silence_alert = True
                            if not self._silence_alert_logged:
                                self._silence_alert_logged = True
                                should_log = True
                    else:
                        self._close_open_silence_span_locked(cur_audio_s)
            if should_log:
                print(
                    f"[WARN] SILENCE_GUARD_TRIGGERED: virtual sink '{self.sink.sink_label}' "
                    f"stayed silent (rms < {self.silence_rms_threshold}) for "
                    f">={self.silence_guard_seconds:.1f}s while playback is active.",
                    flush=True,
                )

    def stop(self) -> dict[str, Any]:
        if not self._running and self._pa is None and self._ffmpeg_proc is None:
            return self.get_live_stats()

        self._running = False
        self._stop_monotonic = time.monotonic()

        for st in (self._lb_stream, self._ka_stream):
            if st is not None:
                try:
                    st.stop_stream()
                    st.close()
                except Exception:
                    pass
        self._lb_stream = None
        self._ka_stream = None

        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None

        # Signal writer thread to exit after draining queued PCM
        try:
            self._queue.put(None, timeout=2.0)
        except queue.Full:
            self._drain_timeout = True
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=10.0)
            if self._writer_thread.is_alive():
                self._drain_timeout = True
            self._writer_thread = None

        stderr_txt = ""
        if self._ffmpeg_proc is not None:
            try:
                if self._ffmpeg_proc.stdin:
                    self._ffmpeg_proc.stdin.close()
            except Exception as exc:
                with self._lock:
                    if self._writer_error is None:
                        self._writer_error = f"stdin_close:{exc}"
            try:
                rc = self._ffmpeg_proc.wait(timeout=20.0)
                self._ffmpeg_returncode = int(rc)
            except subprocess.TimeoutExpired:
                self._ffmpeg_proc.kill()
                self._drain_timeout = True
                self._ffmpeg_returncode = -1
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=3.0)
                self._stderr_thread = None
            try:
                if self._ffmpeg_proc.stderr:
                    self._ffmpeg_proc.stderr.close()
            except Exception:
                pass
            with self._lock:
                stderr_txt = bytes(self._stderr_buf).decode("utf-8", errors="replace").strip()
            self._ffmpeg_proc = None

        with self._lock:
            cur_audio_s = (
                self._total_frames / float(self.sink.sample_rate)
                if self.sink.sample_rate
                else 0.0
            )
            self._close_open_silence_span_locked(cur_audio_s)

        stats = self.get_live_stats()
        stats["out_mp3_path"] = self.out_mp3_path
        stats["file_bytes"] = (
            os.path.getsize(self.out_mp3_path) if os.path.exists(self.out_mp3_path) else 0
        )
        stats["audio_ok"] = bool(
            stats["writer_error"] is None
            and stats["ffmpeg_returncode"] in (None, 0)
            and not stats["drain_timeout"]
            and float(stats["dropped_sec"]) <= 2.0
            and int(stats["file_bytes"]) > 10_000
        )
        if stderr_txt:
            stats["ffmpeg_stderr"] = stderr_txt
        return stats
