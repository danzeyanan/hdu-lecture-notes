"""Direct dual-MP4 lecture ingestion & resumable downloader (v3.0).

Processes authorized local or fetched lecture MP4 streams natively:
  - FFprobe stream inspection + audio selection based on loudness samples
  - Multi-frame PPT vs classroom/chalkboard role classification
  - Single-pass FFmpeg audio extraction to MP3 with silencedetect/volumedetect
  - Streaming raw RGB24 frame decoding into existing SlideDeduplicator / BlackboardTracker
  - Nominal 1x sync_points + contact sheets + versioned runs/<run_id>/ manifest
  - Resumable HTTP Range downloader for authorized streams
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

from core.audit import probe_audio_fast, relpath_str
from core.capture_state import VersionedRunStore, evaluate_capture_status
from core.media_http import open_media
from core.timeline import format_mmss

DEFAULT_AUDIO_BITRATE = "24k"


def _mp3_sample_rate(bitrate: str) -> int:
    """MPEG-1 at 44.1 kHz rounds 24 kbps up to 32. Use MPEG-2 for low rates."""
    rate = str(bitrate).strip().lower()
    try:
        bps = float(rate[:-1]) * 1000 if rate.endswith("k") else float(rate)
    except ValueError:
        return 44100  # Let ffmpeg handle other rate expressions as before.
    return 16000 if bps < 32000 else 44100


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required tool '{name}' not found on PATH.")
    return path


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str:
        return 0.0
    s = str(rate_str).strip()
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            return round(num / den, 4) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(s), 4)
    except ValueError:
        return 0.0


_relpath_str = relpath_str


def spawn_bounded_stderr_drainer(
    pipe: Any,
    *,
    max_bytes: int = 65536,
    tail_bytes: int = 0,
) -> tuple[threading.Thread, Callable[[], bytes]]:
    """Drain a subprocess stderr pipe to EOF while keeping memory strictly bounded.

    Retains up to the first `max_bytes` bytes; if `tail_bytes > 0` and output overflows
    `max_bytes`, also keeps the rolling last `tail_bytes` bytes so trailing summaries
    (such as FFmpeg `volumedetect` totals) are never lost.
    """
    head = bytearray()
    tail = bytearray()
    cap = max(0, int(max_bytes))
    tail_cap = max(0, int(tail_bytes))

    def _drain() -> None:
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if len(head) < cap:
                    room = cap - len(head)
                    head.extend(chunk[:room])
                    rem = chunk[room:]
                else:
                    rem = chunk
                if rem and tail_cap > 0:
                    tail.extend(rem)
                    if len(tail) > tail_cap:
                        del tail[:-tail_cap]
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread, lambda: bytes(head) + bytes(tail)


def _parse_db_value(text: str, pattern: str, default: float = -91.0) -> float:
    m = re.search(pattern, text)
    if not m:
        return default
    raw = m.group(1).strip().lower()
    if raw in ("-inf", "inf", "nan"):
        return default if raw != "inf" else 0.0
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_silence_spans(stderr: str) -> list[dict[str, float]]:
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", stderr)]
    ends = [
        (float(b), float(d))
        for b, d in re.findall(
            r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", stderr
        )
    ]
    spans: list[dict[str, float]] = []
    for idx, (end_t, dur_t) in enumerate(ends):
        start_t = starts[idx] if idx < len(starts) else max(0.0, end_t - dur_t)
        spans.append(
            {
                "audio_start_s": round(start_t, 3),
                "audio_end_s": round(end_t, 3),
                "duration_s": round(dur_t, 3),
            }
        )
    return spans


def probe_video_file(video_path: Path) -> dict[str, Any]:
    """Probe container, video stream, and audio stream metadata via ffprobe."""
    v_path = Path(video_path).resolve()
    if not v_path.is_file():
        raise RuntimeError(f"Video file not found: {v_path.name}")
    ffprobe = _require_tool("ffprobe")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration,size,start_time:"
            "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,"
            "sample_rate,channels,duration,start_time"
        ),
        "-of",
        "json",
        str(v_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(f"ffprobe failed on {v_path.name}: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"ffprobe exited {proc.returncode} on {v_path.name}: {err}")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid JSON for {v_path.name}") from exc

    fmt = data.get("format") or {}
    streams = data.get("streams") or []

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _safe_float(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    video_meta: dict[str, Any] | None = None
    if v_stream is not None:
        avg_fps = _parse_fps(v_stream.get("avg_frame_rate"))
        r_fps = _parse_fps(v_stream.get("r_frame_rate"))
        v_dur = _safe_float(v_stream.get("duration"))
        video_meta = {
            "width": int(v_stream.get("width") or 0),
            "height": int(v_stream.get("height") or 0),
            "codec": str(v_stream.get("codec_name") or ""),
            "fps": avg_fps if avg_fps > 0 else r_fps,
            "duration_s": round(v_dur, 3) if v_dur is not None else None,
        }

    audio_meta: dict[str, Any] | None = None
    if a_stream is not None:
        a_dur = _safe_float(a_stream.get("duration"))
        audio_meta = {
            "codec": str(a_stream.get("codec_name") or ""),
            "sample_rate": int(a_stream.get("sample_rate") or 0),
            "channels": int(a_stream.get("channels") or 0),
            "duration_s": round(a_dur, 3) if a_dur is not None else None,
        }

    fmt_dur = _safe_float(fmt.get("duration"))
    dur_s = fmt_dur if fmt_dur is not None else (
        (video_meta or {}).get("duration_s") or (audio_meta or {}).get("duration_s") or 0.0
    )
    file_bytes = int(fmt.get("size") or v_path.stat().st_size)
    start_time_s = _safe_float(fmt.get("start_time")) or 0.0

    return {
        "path": v_path,
        "file_bytes": file_bytes,
        "duration_s": round(float(dur_s), 3),
        "start_time_s": round(float(start_time_s), 3),
        "video": video_meta,
        "audio": audio_meta,
    }


def probe_audio_loudness(
    video_path: Path,
    duration_s: float = 0.0,
    sample_sec: float = 45.0,
) -> dict[str, Any]:
    """Run a fast FFmpeg volumedetect probe on a slice of the video's first audio stream."""
    ffmpeg = _require_tool("ffmpeg")
    v_path = Path(video_path).resolve()
    dur = float(duration_s or 0.0)

    def _run_slice(offset_s: float) -> tuple[float, float]:
        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats"]
        if offset_s > 0.05:
            cmd.extend(["-ss", f"{offset_s:.2f}"])
        if sample_sec > 0.0:
            cmd.extend(["-t", f"{sample_sec:.2f}"])
        cmd.extend(["-i", str(v_path), "-vn", "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
        except (subprocess.TimeoutExpired, OSError):
            return -91.0, -91.0
        out = proc.stderr or ""
        mean_db = _parse_db_value(out, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        max_db = _parse_db_value(out, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        return mean_db, max_db

    first_offset = min(60.0, dur * 0.15) if dur > 5.0 else 0.0
    mean_db, max_db = _run_slice(first_offset)
    if mean_db <= -65.0 and dur > 90.0:
        alt_mean, alt_max = _run_slice(dur * 0.5)
        if alt_mean > mean_db:
            mean_db, max_db = alt_mean, alt_max

    return {
        "mean_volume_db": round(mean_db, 2),
        "max_volume_db": round(max_db, 2),
        "has_speech": bool(mean_db > -65.0),
    }


def choose_audio_source(
    ppt_info: dict[str, Any] | None,
    teacher_info: dict[str, Any] | None,
    preference: str = "auto",
) -> tuple[str, Path, dict[str, Any]]:
    """Select which video provides the primary lecture audio track.

    Returns `(role_label, video_path, probe_details)`.
    """
    pref = (preference or "auto").strip().lower()
    has_teacher = bool(teacher_info and teacher_info.get("audio") is not None)
    has_ppt = bool(ppt_info and ppt_info.get("audio") is not None)

    if pref == "teacher" and has_teacher and teacher_info is not None:
        return "teacher", Path(teacher_info["path"]), {"preference": pref, "reason": "explicit_teacher"}
    if pref == "ppt" and has_ppt and ppt_info is not None:
        return "ppt", Path(ppt_info["path"]), {"preference": pref, "reason": "explicit_ppt"}

    if has_teacher and not has_ppt and teacher_info is not None:
        return "teacher", Path(teacher_info["path"]), {"preference": pref, "reason": "only_teacher_has_audio"}
    if has_ppt and not has_teacher and ppt_info is not None:
        return "ppt", Path(ppt_info["path"]), {"preference": pref, "reason": "only_ppt_has_audio"}
    if not has_teacher and not has_ppt:
        raise RuntimeError("no_audio_stream_in_videos")

    if teacher_info is None or ppt_info is None:
        raise RuntimeError("missing_video_info_for_audio_selection")
    t_loud = probe_audio_loudness(Path(teacher_info["path"]), duration_s=float(teacher_info.get("duration_s") or 0.0))
    p_loud = probe_audio_loudness(Path(ppt_info["path"]), duration_s=float(ppt_info.get("duration_s") or 0.0))
    details = {"preference": pref, "teacher_loudness": t_loud, "ppt_loudness": p_loud}

    if t_loud["has_speech"] and not p_loud["has_speech"]:
        details["reason"] = "teacher_has_speech_ppt_silent"
        return "teacher", Path(teacher_info["path"]), details
    if p_loud["has_speech"] and not t_loud["has_speech"]:
        details["reason"] = "ppt_has_speech_teacher_silent"
        return "ppt", Path(ppt_info["path"]), details

    if t_loud["has_speech"] and p_loud["has_speech"]:
        if p_loud["mean_volume_db"] > t_loud["mean_volume_db"] + 6.0:
            details["reason"] = "ppt_significantly_louder"
            return "ppt", Path(ppt_info["path"]), details
        details["reason"] = "prefer_teacher_mic"
        return "teacher", Path(teacher_info["path"]), details

    details["reason"] = "both_quiet_default_teacher"
    return "teacher", Path(teacher_info["path"]), details


def _read_exact(stream, n_bytes: int) -> bytes:
    """Read exactly `n_bytes` from a binary pipe, returning short bytes only on EOF."""
    chunks: list[bytes] = []
    remaining = n_bytes
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def extract_sample_frame(
    video_path: Path,
    timestamp_s: float,
    width: int,
    height: int,
) -> Any | None:
    """Decode one RGB24 frame from `video_path` at `timestamp_s` into a PIL Image."""
    from PIL import Image

    if width <= 0 or height <= 0:
        return None
    ffmpeg = _require_tool("ffmpeg")
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
    if timestamp_s > 0.05:
        cmd.extend(["-ss", f"{timestamp_s:.2f}"])
    cmd.extend(
        [
            "-i",
            str(Path(video_path).resolve()),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )
    expected = width * height * 3
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0 or len(proc.stdout) < expected:
        return None
    return Image.frombytes("RGB", (width, height), proc.stdout[:expected])


def _score_ppt_frame(img: Any) -> tuple[float, str]:
    import numpy as np
    from PIL import Image

    from vision.blackboard import detect_blackboard_bbox
    from vision.slide_dedup import _rgb_max_min, classify_video_source

    src_cls = classify_video_source(img)
    role = str(src_cls.get("role") or "classroom_camera")
    small = img.convert("RGB").resize((160, 120), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    bright_ratio = float((luma > 165.0).mean())
    mean_luma = float(luma.mean())
    score = bright_ratio * 2.0 + (mean_luma / 255.0) * 0.5
    if role == "direct_ppt":
        score += 0.8
    elif role == "dark_chalkboard":
        score -= 0.6

    # Classroom-camera geometry penalty: real dark-green chalkboard on the right half
    if role != "direct_ppt":
        w, h = img.size
        fallback_box = (
            max(0, int(round(w * 0.42))),
            max(0, int(round(h * 0.09))),
            min(w, int(round(w * 0.98))),
            min(h, int(round(h * 0.88))),
        )
        bbox = detect_blackboard_bbox(img)
        if bbox != fallback_box and bbox[2] >= int(round(w * 0.65)):
            crop_s = img.crop(bbox).convert("RGB").resize((160, 100), Image.Resampling.BILINEAR)
            carr = np.asarray(crop_s, dtype=np.float32)
            cr, cg, cb = carr[:, :, 0], carr[:, :, 1], carr[:, :, 2]
            cluma = 0.299 * cr + 0.587 * cg + 0.114 * cb
            cmx, cmn = _rgb_max_min(carr)
            cchroma = cmx - cmn
            dark_board_ratio = float(
                ((cluma >= 16.0) & (cluma <= 115.0) & ((cg - cr) >= -8.0) & ((cg - cb) >= -10.0) & (cchroma <= 65.0)).mean()
            )
            if dark_board_ratio >= 0.25:
                score -= 1.2
    return score, role


def classify_video_files(
    video_paths: list[Path],
) -> tuple[Path | None, Path | None, dict[str, Any]]:
    """Auto-classify 1 or 2 video files into `(ppt_video, teacher_video, meta)`."""
    paths = [Path(p).resolve() for p in video_paths]
    if not paths:
        raise ValueError("classify_video_files requires at least 1 video path")
    if len(paths) > 2:
        raise ValueError(f"Expected 1 or 2 video files, got {len(paths)}")

    probes = [probe_video_file(p) for p in paths]
    if len(paths) == 1:
        info = probes[0]
        v = info.get("video") or {}
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        dur = float(info.get("duration_s") or 0.0)
        roles: list[str] = []
        for frac in (0.15, 0.45, 0.75):
            ts = min(max(0.0, dur - 0.1), dur * frac) if dur > 0.2 else 0.0
            im = extract_sample_frame(paths[0], ts, w, h)
            if im is not None:
                _, role = _score_ppt_frame(im)
                roles.append(role)
        primary_role = max(set(roles), key=roles.count) if roles else "direct_ppt"
        return paths[0], None, {"single_stream": True, "primary_role": primary_role, "probes": probes}

    max_pixels = max(
        (int((p.get("video") or {}).get("width") or 0) * int((p.get("video") or {}).get("height") or 0) for p in probes),
        default=0,
    )
    min_pixels = min(
        (int((p.get("video") or {}).get("width") or 0) * int((p.get("video") or {}).get("height") or 0) for p in probes),
        default=0,
    )

    scored: list[tuple[float, int, Path, list[str]]] = []
    for idx, info in enumerate(probes):
        v = info.get("video") or {}
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        dur = float(info.get("duration_s") or 0.0)
        frame_scores: list[float] = []
        frame_roles: list[str] = []
        for frac in (0.15, 0.45, 0.75):
            ts = min(max(0.0, dur - 0.1), dur * frac) if dur > 0.2 else 0.0
            im = extract_sample_frame(info["path"], ts, w, h)
            if im is not None:
                sc, role = _score_ppt_frame(im)
                frame_scores.append(sc)
                frame_roles.append(role)
        med_score = float(statistics.median(frame_scores)) if frame_scores else 0.0
        pixels = w * h
        if min_pixels > 0 and max_pixels >= 1.5 * min_pixels and pixels == max_pixels:
            med_score += 0.35
        scored.append((med_score, idx, info["path"], frame_roles))

    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    ppt_path = scored[0][2]
    teacher_path = scored[1][2]
    return (
        ppt_path,
        teacher_path,
        {
            "single_stream": False,
            "ppt_score": round(scored[0][0], 3),
            "teacher_score": round(scored[1][0], 3),
            "ppt_sample_roles": scored[0][3],
            "teacher_sample_roles": scored[1][3],
            "probes": probes,
        },
    )


def extract_audio_to_mp3(
    video_path: Path,
    out_mp3_path: Path,
    *,
    bitrate: str = DEFAULT_AUDIO_BITRATE,
    max_duration_s: float = 0.0,
    source_role: str = "teacher",
) -> dict[str, Any]:
    """Extract first audio track from video_path to mono MP3 in a single pass."""
    ffmpeg = _require_tool("ffmpeg")
    sample_rate = _mp3_sample_rate(bitrate)
    v_path = Path(video_path).resolve()
    mp3_path = Path(out_mp3_path).resolve()
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-y", "-i", str(v_path)]
    if max_duration_s and max_duration_s > 0.0:
        cmd.extend(["-t", f"{float(max_duration_s):.3f}"])
    cmd.extend(
        [
            "-vn",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-c:a",
            "libmp3lame",
            "-b:a",
            str(bitrate),
            "-af",
            "silencedetect=noise=-55dB:d=5,volumedetect",
            str(mp3_path),
        ]
    )

    proc = subprocess.run(
        cmd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )
    stderr = proc.stderr or ""
    silence_spans = _parse_silence_spans(stderr)
    mean_db = _parse_db_value(stderr, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
    max_db = _parse_db_value(stderr, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
    max_rms = 0.0 if max_db <= -90.0 else round(32767.0 * (10.0 ** (max_db / 20.0)), 2)

    file_bytes = mp3_path.stat().st_size if mp3_path.is_file() else 0
    probe = probe_audio_fast(mp3_path) if (proc.returncode == 0 and mp3_path.is_file()) else {}
    audio_sec = float(probe.get("duration_s") or 0.0)

    return {
        "out_mp3_path": "audio.mp3",
        "audio_sec": round(audio_sec, 3),
        "file_bytes": int(file_bytes),
        "sample_rate": int(probe.get("sample_rate") or sample_rate),
        "channels": 1,
        "bitrate": str(bitrate),
        "source_role": str(source_role),
        "max_volume_db": round(max_db, 2),
        "mean_volume_db": round(mean_db, 2),
        "max_rms": max_rms,
        "silence_alert": bool(max_rms < 20.0),
        "silence_spans": silence_spans,
        "dropped_sec": 0.0,
        "writer_error": None if proc.returncode == 0 else (stderr.strip()[:400] or f"ffmpeg_exit_{proc.returncode}"),
        "ffmpeg_returncode": int(proc.returncode),
        "drain_timeout": False,
    }


def iter_video_frames(
    video_path: Path,
    width: int,
    height: int,
    *,
    fps: float = 0.5,
    max_duration_s: float = 0.0,
    duration_s: float = 0.0,
) -> Iterator[tuple[float, Any]]:
    """Stream native-resolution RGB24 frames from `video_path` via FFmpeg stdout pipe."""
    from PIL import Image

    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions: {width}x{height}")
    rate = max(0.05, float(fps))
    ffmpeg = _require_tool("ffmpeg")

    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(Path(video_path).resolve())]
    if max_duration_s and max_duration_s > 0.0:
        cmd.extend(["-t", f"{float(max_duration_s):.3f}"])
    cmd.extend(
        [
            "-vf",
            f"fps={rate:g}:start_time=0:round=near:eof_action=pass",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ]
    )

    frame_bytes = int(width) * int(height) * 3
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err_thread, get_stderr = spawn_bounded_stderr_drainer(proc.stderr, max_bytes=65536)

    idx = 0
    exhausted = False
    try:
        if proc.stdout is None:
            raise RuntimeError("FFmpeg stdout pipe unavailable")
        while True:
            buf = _read_exact(proc.stdout, frame_bytes)
            if len(buf) < frame_bytes:
                exhausted = True
                break
            ts = idx / rate
            if duration_s > 0.0 and ts > duration_s:
                ts = duration_s
            img = Image.frombytes("RGB", (int(width), int(height)), buf)
            idx += 1
            yield (round(ts, 2), img)
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if not exhausted and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            rc = proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc = proc.wait(timeout=5.0)
        err_thread.join(timeout=5.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if exhausted and rc != 0:
        err_txt = get_stderr().decode("utf-8", errors="replace").strip()[:400]
        raise RuntimeError(f"FFmpeg frame extraction failed (exit={rc}): {err_txt}")


def _parse_content_range_total(header_val: str | None) -> int | None:
    if not header_val:
        return None
    m = re.search(r"/(\d+)\s*$", header_val.strip())
    return int(m.group(1)) if m else None


def _probe_range_support(
    url: str,
    headers: dict[str, str],
    timeout: float,
) -> tuple[bool, int | None]:
    """Probe whether server supports HTTP byte Ranges and determine total size."""
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with open_media(req, timeout=min(timeout, 20.0)) as resp:
            ar = str(resp.headers.get("Accept-Ranges") or "").lower()
            cl = resp.headers.get("Content-Length")
            total = int(cl) if (cl and cl.isdigit()) else None
            if "bytes" in ar and total and total > 0:
                return True, total
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    try:
        probe_hdrs = dict(headers)
        probe_hdrs["Range"] = "bytes=0-0"
        req = urllib.request.Request(url, headers=probe_hdrs, method="GET")
        with open_media(req, timeout=min(timeout, 20.0)) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            _ = resp.read(1)
            if status == 206:
                total = _parse_content_range_total(resp.headers.get("Content-Range"))
                if total and total > 0:
                    return True, total
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    return False, None


def _download_parallel_ranges(
    url: str,
    dest: Path,
    part_path: Path,
    base_headers: dict[str, str],
    total_bytes: int,
    *,
    connections: int,
    part_size: int,
    timeout: float,
    max_retries: int,
    label: str,
) -> dict[str, Any]:
    """Download byte ranges in parallel into a pre-allocated `.part` file."""
    from concurrent.futures import ThreadPoolExecutor

    start_wall = time.monotonic()
    step = max(64 * 1024, int(part_size))
    ranges = [
        (start, min(start + step - 1, total_bytes - 1))
        for start in range(0, total_bytes, step)
    ]

    with part_path.open("wb") as fh:
        fh.truncate(total_bytes)

    lock = threading.Lock()
    state = {"done_bytes": 0, "last_log": time.monotonic()}
    tot_mb = total_bytes / (1024.0 * 1024.0)

    def _fetch_one(rng: tuple[int, int]) -> int:
        s, e = rng
        expected = e - s + 1
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            req_hdrs = dict(base_headers)
            req_hdrs["Range"] = f"bytes={s}-{e}"
            req = urllib.request.Request(url, headers=req_hdrs, method="GET")
            try:
                with open_media(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", resp.getcode()))
                    if status != 206:
                        raise RuntimeError(f"Expected HTTP 206 for range request on {label}, got {status}")
                    chunks: list[bytes] = []
                    got = 0
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        got += len(chunk)
                    if got != expected:
                        raise http.client.IncompleteRead(b"", expected - got)
                    data = b"".join(chunks)
                with lock:
                    with part_path.open("r+b") as fh:
                        fh.seek(s)
                        fh.write(data)
                    state["done_bytes"] += expected
                    now = time.monotonic()
                    if (now - state["last_log"]) >= 3.0:
                        elapsed = max(0.001, now - start_wall)
                        dl_mb = state["done_bytes"] / (1024.0 * 1024.0)
                        print(
                            f"  [DL] {label}: {dl_mb:.1f}/{tot_mb:.1f} MiB "
                            f"({dl_mb / elapsed:.2f} MiB/s, {connections}c)",
                            flush=True,
                        )
                        state["last_log"] = now
                return expected
            except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead, RuntimeError) as exc:
                last_exc = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 401, 403, 404):
                    raise RuntimeError(f"Download failed for {label}: HTTP {exc.code}") from exc
                if attempt >= max_retries:
                    break
                time.sleep(min(8.0, float(2 ** attempt)))
        raise RuntimeError(
            f"Range chunk download failed for {label} after {max_retries + 1} attempts: {type(last_exc).__name__}"
        )

    try:
        with ThreadPoolExecutor(max_workers=connections) as pool:
            futs = [pool.submit(_fetch_one, r) for r in ranges]
            for fut in futs:
                fut.result()
    except Exception:
        if part_path.is_file():
            try:
                part_path.unlink()
            except OSError:
                pass
        raise

    actual_size = part_path.stat().st_size if part_path.is_file() else 0
    if actual_size != total_bytes:
        raise RuntimeError(f"Downloaded size mismatch for {label}: {actual_size} != {total_bytes}")

    os.replace(part_path, dest)
    elapsed_total = max(0.001, time.monotonic() - start_wall)
    print(
        f"  [DL] {label}: done {tot_mb:.1f} MiB in {elapsed_total:.1f}s "
        f"({tot_mb / elapsed_total:.2f} MiB/s, {connections}c)",
        flush=True,
    )
    return {
        "label": label,
        "file_bytes": int(total_bytes),
        "expected_bytes": int(total_bytes),
        "elapsed_sec": round(elapsed_total, 2),
        "resumed_attempts": 0,
        "connections": int(connections),
    }


def download_media_file(
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
    max_retries: int = 4,
    chunk_size: int = 1024 * 1024,
    label: str = "video",
    connections: int = 1,
    part_size: int = 2 * 1024 * 1024,
) -> dict[str, Any]:
    """Download a remote MP4 with HTTP Range resume or parallel ranges."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(dest.name + ".part")
    base_headers = dict(headers or {})
    base_headers.setdefault("User-Agent", "Mozilla/5.0")

    n_conn = max(1, int(connections))
    if n_conn > 1:
        supports_ranges, total_bytes = _probe_range_support(url, base_headers, timeout=timeout)
        min_parallel_bytes = max(2 * int(part_size), 128 * 1024)
        if supports_ranges and total_bytes is not None and total_bytes >= min_parallel_bytes:
            return _download_parallel_ranges(
                url,
                dest,
                part_path,
                base_headers,
                total_bytes,
                connections=n_conn,
                part_size=part_size,
                timeout=timeout,
                max_retries=max_retries,
                label=label,
            )

    expected_total: int | None = None
    last_err: Exception | None = None
    start_wall = time.monotonic()

    for attempt in range(max_retries + 1):
        existing = part_path.stat().st_size if part_path.is_file() else 0
        req_headers = dict(base_headers)
        if existing > 0:
            req_headers["Range"] = f"bytes={existing}-"

        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with open_media(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", resp.getcode()))
                if status == 206 and existing > 0:
                    mode = "ab"
                    downloaded = existing
                    cr_total = _parse_content_range_total(resp.headers.get("Content-Range"))
                    if cr_total is not None:
                        expected_total = cr_total
                    else:
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            expected_total = existing + int(cl)
                elif status == 200:
                    mode = "wb"
                    downloaded = 0
                    cl = resp.headers.get("Content-Length")
                    expected_total = int(cl) if (cl and cl.isdigit()) else None
                else:
                    raise RuntimeError(f"Unexpected HTTP status {status} while downloading {label}")

                last_log = time.monotonic()
                session_bytes = 0
                session_start = time.monotonic()
                with part_path.open(mode) as fh:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        fh.write(chunk)
                        downloaded += len(chunk)
                        session_bytes += len(chunk)
                        now = time.monotonic()
                        if (now - last_log) >= 3.0:
                            elapsed = max(0.001, now - session_start)
                            speed_mb = (session_bytes / (1024.0 * 1024.0)) / elapsed
                            dl_mb = downloaded / (1024.0 * 1024.0)
                            if expected_total:
                                tot_mb = expected_total / (1024.0 * 1024.0)
                                print(
                                    f"  [DL] {label}: {dl_mb:.1f}/{tot_mb:.1f} MiB ({speed_mb:.1f} MiB/s)",
                                    flush=True,
                                )
                            else:
                                print(f"  [DL] {label}: {dl_mb:.1f} MiB ({speed_mb:.1f} MiB/s)", flush=True)
                            last_log = now

                if expected_total is not None and expected_total > 0 and downloaded != expected_total:
                    raise http.client.IncompleteRead(b"", expected_total - downloaded)

                os.replace(part_path, dest)
                elapsed_total = max(0.001, time.monotonic() - start_wall)
                size_mb = downloaded / (1024.0 * 1024.0)
                print(
                    f"  [DL] {label}: done {size_mb:.1f} MiB in {elapsed_total:.1f}s "
                    f"({size_mb / elapsed_total:.1f} MiB/s)",
                    flush=True,
                )
                return {
                    "label": label,
                    "file_bytes": int(downloaded),
                    "expected_bytes": expected_total,
                    "elapsed_sec": round(elapsed_total, 2),
                    "resumed_attempts": attempt,
                }
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead) as exc:
            last_err = exc
            # Do not retry permanent HTTP 4xx errors other than 416/429
            if isinstance(exc, urllib.error.HTTPError):
                if exc.code == 416 and expected_total is not None and part_path.is_file():
                    if part_path.stat().st_size == expected_total:
                        os.replace(part_path, dest)
                        return {
                            "label": label,
                            "file_bytes": int(expected_total),
                            "expected_bytes": expected_total,
                            "elapsed_sec": round(time.monotonic() - start_wall, 2),
                            "resumed_attempts": attempt,
                        }
                elif exc.code in (400, 401, 403, 404):
                    raise RuntimeError(f"Download failed for {label}: HTTP {exc.code}") from exc
            if attempt >= max_retries:
                break
            backoff = min(8.0, float(2 ** attempt))
            print(
                f"  [WARN] {label} download interrupted ({type(exc).__name__}); "
                f"resuming in {backoff:.0f}s (retry {attempt + 1}/{max_retries})...",
                flush=True,
            )
            time.sleep(backoff)

    raise RuntimeError(f"Download failed for {label} after {max_retries + 1} attempts: {type(last_err).__name__}")


def _sanitize_media_meta(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if info is None:
        return None
    v = info.get("video") or {}
    a = info.get("audio") or {}
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "video_codec": str(v.get("codec") or ""),
        "video_fps": float(v.get("fps") or 0.0),
        "audio_codec": str(a.get("codec") or "") if a else None,
        "duration_s": round(float(info.get("duration_s") or 0.0), 3),
        "file_bytes": int(info.get("file_bytes") or 0),
    }


def _build_exact_sync_points(
    audio_duration_s: float,
    *,
    course_duration_s: float | None = None,
    audio_start_s: float = 0.0,
    step_s: float = 10.0,
) -> list[dict[str, Any]]:
    a_dur = max(0.0, float(audio_duration_s))
    a_start = max(0.0, float(audio_start_s))
    full_dur = max(float(course_duration_s or 0.0), a_start + a_dur)
    if a_dur <= 0.0:
        return []
    pts: list[dict[str, Any]] = []
    t = 0.0
    while t < a_dur - 0.1:
        pts.append(
            {
                "wall_sec": round(t, 2),
                "audio_sec": round(t, 2),
                "video_currentTime": round(a_start + t, 2),
                "duration": round(full_dur, 2),
                "playbackRate": 1.0,
                "paused": False,
                "ended": False,
            }
        )
        t += step_s
    pts.append(
        {
            "wall_sec": round(a_dur, 2),
            "audio_sec": round(a_dur, 2),
            "video_currentTime": round(a_start + a_dur, 2),
            "duration": round(full_dur, 2),
            "playbackRate": 1.0,
            "paused": False,
            "ended": False,
        }
    )
    return pts


def rebuild_session_sheets(session_dir: Path, manifest: dict[str, Any], *, clean: bool = False) -> dict[str, list[str]]:
    from core.audit import resolve_session_relpath
    from vision.contact_sheet import build_contact_sheets, filter_blackboard_for_sheets, filter_slides_for_sheets

    sheets_dir = session_dir / ("sheets_clean" if clean else "sheets")
    slides = manifest.get("slides", [])
    if clean and slides:
        slides, _ = filter_slides_for_sheets(slides, session_dir)
    ppt_items = []
    for s in slides:
        resolved, _ = resolve_session_relpath(session_dir, str(s.get("path") or ""))
        if resolved is None:
            continue
        tag = s.get("_sheet_tag") or ("红笔" if s.get("has_annotations") else "PPT")
        lbl = f"#{s['index']:02d} | {format_mmss(s['t_start'])}-{format_mmss(s['t_end'])} | {tag}"
        ppt_items.append({"path": str(resolved), "label": lbl})
    ppt_sheets = build_contact_sheets(
        ppt_items, sheets_dir, prefix="ppt_sheet", cols=3, rows=2, min_tile_w=400, max_tile_w=540
    )

    bbs = manifest.get("blackboard", [])
    if clean and bbs:
        bbs, _ = filter_blackboard_for_sheets(bbs, session_dir)
    bb_items = []
    for b in bbs:
        resolved, _ = resolve_session_relpath(session_dir, str(b.get("enhanced_path") or ""))
        if resolved is None:
            continue
        lbl = f"BB#{b['index']:02d} | {format_mmss(b['lecture_ts'])} | 黑板增强"
        bb_items.append({"path": str(resolved), "label": lbl})
    bb_sheets = build_contact_sheets(
        bb_items, sheets_dir, prefix="bb_sheet", cols=2, rows=2, min_tile_w=460, max_tile_w=640
    )

    return {
        "ppt_sheets": [_relpath_str(p, session_dir) for p in ppt_sheets],
        "bb_sheets": [_relpath_str(p, session_dir) for p in bb_sheets],
    }


_rebuild_sheets = rebuild_session_sheets


def ingest_lecture_videos(
    *,
    course: str,
    session_name: str,
    session_dir: Path,
    ppt_video: Path | None = None,
    teacher_video: Path | None = None,
    videos: list[Path] | None = None,
    fps: float = 0.5,
    bb_fps: float = 0.25,
    audio_source: str = "auto",
    audio_bitrate: str = DEFAULT_AUDIO_BITRATE,
    trim_ppt_margins_flag: bool = False,
    no_blackboard: bool = False,
    max_lecture_minutes: float = 0.0,
    capture_backend: str = "video_ingest",
    run_id: str | None = None,
    legacy_flat: bool = False,
    videos_kept: bool = False,
    build_sheets: bool = True,
) -> dict[str, Any]:
    """Ingest 1 or 2 lecture MP4 files directly into a v3.0 versioned session folder."""
    from vision.blackboard import BlackboardTracker
    from vision.slide_dedup import SlideDeduplicator, trim_ppt_margins

    s_dir = Path(session_dir).resolve()
    actual_run_id = run_id or VersionedRunStore.make_run_id()
    if legacy_flat:
        artifact_dir = s_dir
        subdirs = ("slides", "blackboard", "sheets") if build_sheets else ("slides", "blackboard")
        for sub in subdirs:
            (artifact_dir / sub).mkdir(parents=True, exist_ok=True)
    else:
        artifact_dir = VersionedRunStore.prepare_run_dir(s_dir, actual_run_id, create_sheets=build_sheets)

    slides_dir = artifact_dir / "slides"
    bb_dir = artifact_dir / "blackboard"
    audio_path = artifact_dir / "audio.mp3"
    manifest_path = artifact_dir / "manifest.json"
    attempt_path = artifact_dir / "attempt.json"

    t_start_wall = time.monotonic()

    # Step 1: Resolve PPT & teacher streams
    single_primary_role = "direct_ppt"
    if ppt_video is None and teacher_video is None:
        if not videos:
            raise ValueError("Must supply --ppt-video, --teacher-video, or --video.")
        ppt_video, teacher_video, cls_meta = classify_video_files(videos)
        single_primary_role = str(cls_meta.get("primary_role") or "direct_ppt")

    ppt_info = probe_video_file(ppt_video) if ppt_video is not None else None
    teacher_info = probe_video_file(teacher_video) if teacher_video is not None else None
    layout_degraded = "single_video_only" if (ppt_info is None or teacher_info is None) else None

    full_duration_s = max(
        float((ppt_info or {}).get("duration_s") or 0.0),
        float((teacher_info or {}).get("duration_s") or 0.0),
    )
    max_lecture_sec = max(0.0, float(max_lecture_minutes or 0.0) * 60.0)
    effective_limit_s = max_lecture_sec if (max_lecture_sec > 0.0 and max_lecture_sec < full_duration_s - 0.5) else 0.0

    # Step 2: Select & extract audio in one pass
    audio_role, audio_video_path, _audio_choice_meta = choose_audio_source(
        ppt_info, teacher_info, preference=audio_source
    )
    print(
        f"[INFO] [{session_name}] Extracting audio ({audio_role} stream -> {audio_bitrate} mono MP3)...",
        flush=True,
    )
    audio_stats = extract_audio_to_mp3(
        audio_video_path,
        audio_path,
        bitrate=audio_bitrate,
        max_duration_s=effective_limit_s,
        source_role=audio_role,
    )

    # Step 3: Native-resolution PPT slide deduplication
    dedup = SlideDeduplicator(out_dir=slides_dir, ink_debounce_frames=2)
    captured_frames = 0
    ppt_flip_times: list[float] = []
    if ppt_info is not None and ppt_info.get("video"):
        pv = ppt_info["video"]
        pw, ph = int(pv["width"]), int(pv["height"])
        print(
            f"[INFO] [{session_name}] Decoding PPT stream {pw}x{ph} @ {fps:g} fps...",
            flush=True,
        )
        for ts, frame in iter_video_frames(
            Path(ppt_info["path"]),
            pw,
            ph,
            fps=fps,
            max_duration_s=effective_limit_s,
            duration_s=float(ppt_info["duration_s"] or 0.0),
        ):
            captured_frames += 1
            if trim_ppt_margins_flag:
                box = trim_ppt_margins((0, 0, frame.width, frame.height))
                frame = frame.crop(box)
            ev = dedup.process_frame(frame, lecture_ts=ts)
            if ev == "flip":
                ppt_flip_times.append(ts)
    slide_records = dedup.finalize()

    # Step 4: Native-resolution blackboard extraction
    bb_records = []
    run_bb = False
    bb_info: dict[str, Any] | None = None
    if not no_blackboard:
        if teacher_info is not None and teacher_info.get("video"):
            run_bb = True
            bb_info = teacher_info
        elif ppt_info is not None and ppt_info.get("video") and single_primary_role != "direct_ppt":
            run_bb = True
            bb_info = ppt_info

    if run_bb and bb_info is not None and bb_info.get("video"):
        tv = bb_info["video"]
        tw, th = int(tv["width"]), int(tv["height"])
        print(
            f"[INFO] [{session_name}] Decoding teacher/board stream {tw}x{th} @ {bb_fps:g} fps...",
            flush=True,
        )
        bb_tracker = BlackboardTracker(out_dir=bb_dir)
        flip_idx = 0
        for ts, frame in iter_video_frames(
            Path(bb_info["path"]),
            tw,
            th,
            fps=bb_fps,
            max_duration_s=effective_limit_s,
            duration_s=float(bb_info["duration_s"] or 0.0),
        ):
            while flip_idx < len(ppt_flip_times) and ts >= ppt_flip_times[flip_idx]:
                bb_tracker.flush_on_slide_flip()
                flip_idx += 1
            bb_tracker.process_frame(frame, lecture_ts=ts)
        bb_records = bb_tracker.finalize()

    # Step 5: Normalize relative POSIX paths & build manifest
    slide_dicts = []
    for s in slide_records:
        d = s.to_dict()
        d["path"] = _relpath_str(d["path"], artifact_dir)
        slide_dicts.append(d)
    bb_dicts = []
    for b in bb_records:
        d = b.to_dict()
        d["raw_path"] = _relpath_str(d["raw_path"], artifact_dir)
        d["enhanced_path"] = _relpath_str(d["enhanced_path"], artifact_dir)
        bb_dicts.append(d)

    video_durs = [
        float((info.get("video") or {}).get("duration_s") or info.get("duration_s") or 0.0)
        for info in (ppt_info, teacher_info)
        if info is not None
    ]
    source_video_duration_s = max(video_durs, default=full_duration_s)
    target_duration_s = effective_limit_s if effective_limit_s > 0.0 else source_video_duration_s
    mp3_dur_s = float(audio_stats.get("audio_sec") or 0.0)
    audio_info_src = (teacher_info if audio_role == "teacher" else ppt_info) or {}
    source_audio_dur_s = float((audio_info_src.get("audio") or {}).get("duration_s") or mp3_dur_s)

    lecture_captured_sec = round(target_duration_s or mp3_dur_s, 2)
    stop_reason = "max_lecture_minutes_reached" if effective_limit_s > 0.0 else "video_ended"
    sync_points = _build_exact_sync_points(mp3_dur_s, course_duration_s=target_duration_s, audio_start_s=0.0, step_s=10.0)

    manifest: dict[str, Any] = {
        "schema_version": "3.2.0",
        "run_id": actual_run_id if not legacy_flat else "legacy",
        "course": course,
        "session": session_name,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stop_reason": stop_reason,
        "layout_degraded": layout_degraded,
        "speed_hint": 1.0,
        "effective_speed": 1.0,
        "lecture_captured_sec": lecture_captured_sec,
        "capture_backend": capture_backend,
        "visual_mode": "v3_native_mp4",
        "media_timing": {
            "source_video_duration_s": round(source_video_duration_s, 3),
            "target_duration_s": round(target_duration_s, 3),
            "target_range": [0.0, round(target_duration_s, 3)],
            "source_audio_duration_s": round(source_audio_dur_s, 3),
            "audio_start_s": 0.0,
            "mp3_duration_s": round(mp3_dur_s, 3),
            "playable_audio_range": [0.0, round(mp3_dur_s, 3)],
            "is_clipped": bool(effective_limit_s > 0.0),
            "video_only_tail_verified": bool(
                target_duration_s > 0.0 and mp3_dur_s >= target_duration_s - 1.0
            ),
        },
        "had_fallback": False,
        "fallback_reason": None,
        "visual_anomalies": [],
        "captured_frames": captured_frames,
        "audio": audio_stats,
        "slides": slide_dicts,
        "blackboard": bb_dicts,
        "events": [],
        "sync_points": sync_points,
        "source_media": {
            "ppt": _sanitize_media_meta(ppt_info),
            "teacher": _sanitize_media_meta(teacher_info),
            "audio_source_role": audio_role,
            "videos_kept": bool(videos_kept),
        },
    }
    if build_sheets:
        sheets = _rebuild_sheets(artifact_dir, manifest)
    else:
        sheets = {"ppt_sheets": [], "bb_sheets": []}
    manifest["sheets"] = sheets

    verdict = evaluate_capture_status(manifest, artifact_dir)
    manifest["capture_status"] = verdict["capture_status"]
    manifest["audio_ok"] = verdict["audio_ok"]
    manifest["review_flags"] = verdict["review_flags"]
    manifest["exit_code"] = verdict["exit_code"]

    VersionedRunStore.atomic_write_json(manifest_path, manifest)
    attempt_record = {
        "run_id": actual_run_id,
        "session": session_name,
        "attempt_status": "recorded" if verdict["exit_code"] == 0 else "failed",
        "capture_status": verdict["capture_status"],
        "stop_reason": stop_reason,
        "audio_ok": verdict["audio_ok"],
        "review_flags": verdict["review_flags"],
        "exit_code": verdict["exit_code"],
        "visual_mode": "v3_native_mp4",
        "effective_speed": 1.0,
        "lecture_captured_sec": lecture_captured_sec,
        "audio_sec": audio_stats.get("audio_sec", 0.0),
        "slides": len(slide_dicts),
        "blackboard": len(bb_dicts),
        "manifest_path": _relpath_str(manifest_path, s_dir),
    }
    VersionedRunStore.atomic_write_json(attempt_path, attempt_record)

    if not legacy_flat:
        promoted = VersionedRunStore.promote_run(s_dir, actual_run_id, verdict["capture_status"])
        manifest["promoted_to_current"] = promoted

    elapsed = time.monotonic() - t_start_wall
    size_mb = audio_stats.get("file_bytes", 0) / (1024.0 * 1024.0)
    print(f"\n=== Ingest Summary ({session_name} | run={actual_run_id} | {elapsed:.1f}s) ===")
    print(f"  Artifact dir : {artifact_dir}")
    print(
        f"  Status       : {verdict['capture_status']} "
        f"(stop={stop_reason}, audio_ok={verdict['audio_ok']}, exit={verdict['exit_code']})"
    )
    print(
        f"  Audio MP3    : {audio_path} ({size_mb:.2f} MB, {audio_stats.get('audio_sec', 0):.1f}s, "
        f"src={audio_role}, max_rms={audio_stats.get('max_rms', 0):.0f})"
    )
    print(f"  Slides saved : {len(slide_dicts)} -> {len(sheets['ppt_sheets'])} PPT sheet(s)")
    print(f"  Blackboard   : {len(bb_dicts)} -> {len(sheets['bb_sheets'])} BB sheet(s)")
    if verdict["review_flags"]:
        print(f"  Flags        : {verdict['review_flags']}")
    return manifest
