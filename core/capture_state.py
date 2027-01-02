"""Pure-stdlib capture state machine, sink allocator, status evaluator & versioned run store.

Zero Win32 / PyAudio / Chrome / PIL imports so every reliability rule is directly unit-testable
on Windows, Linux, and CI with fake clocks and synthetic manifests.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from core.audit import resolve_session_relpath
from core.timeline import build_timeline, load_session_manifest

STATUS_RANK = {"failed": 0, "partial": 1, "review": 2, "complete": 3}
HARD_FAIL_STOP_REASONS = frozenset(
    {
        "stalled_buffering",
        "cdp_disconnected",
        "video_not_ready",
        "sink_error",
        "select_failed",
    }
)


def parse_session_label_number(session_label: str) -> int | None:
    """Return session integer if label matches `S39` or `39`; else None."""
    m = re.fullmatch(r"[sS]?(\d+)", str(session_label or "").strip())
    return int(m.group(1)) if m else None


def resolve_single_session_policy(
    session_label: str,
    *,
    is_hdu_target: bool,
    current_page: bool,
    from_start_flag: bool | None,
) -> dict[str, Any]:
    """Decide whether a single-session run must select/verify the HDU session and rewind."""
    num = parse_session_label_number(session_label)
    if current_page:
        return {
            "session_num": None,
            "require_select": False,
            "from_start": False if from_start_flag is None else bool(from_start_flag),
            "mode": "current_page",
        }
    if is_hdu_target and num is not None:
        return {
            "session_num": num,
            "require_select": True,
            "from_start": True if from_start_flag is None else bool(from_start_flag),
            "mode": "select_session",
        }
    return {
        "session_num": num,
        "require_select": False,
        "from_start": False if from_start_flag is None else bool(from_start_flag),
        "mode": "custom_label",
    }


def allocate_worker_sinks(
    sinks: list[Any],
    requested_parallel: int,
    *,
    preferred_keyword: str | None = None,
    owned_labels: set[str] | None = None,
    strict: bool = False,
) -> list[Any]:
    """Exclusively allocate active, unmuted virtual sinks that are idle or owned by us.

    Never duplicates a sink across workers and never silently steals a busy/other-worker sink.
    """
    owned_low = {str(lbl).lower() for lbl in (owned_labels or set()) if lbl}
    usable = [
        s
        for s in sinks
        if bool(getattr(s, "active", True))
        and not bool(getattr(s, "muted", False))
        and (
            bool(getattr(s, "idle", False))
            or str(getattr(s, "sink_label", "")).lower() in owned_low
        )
    ]

    if preferred_keyword:
        pk = preferred_keyword.lower().strip()
        pool = usable if strict else [s for s in sinks if bool(getattr(s, "active", True)) and not bool(getattr(s, "muted", False))]
        exact = [s for s in pool if str(getattr(s, "sink_label", "")).lower() == pk]
        if exact:
            return exact[:1]
        matched = [
            s
            for s in pool
            if pk in str(getattr(s, "sink_label", "")).lower()
            or pk in str(getattr(s, "keyword", "")).lower()
        ]
        if len(matched) == 1:
            return matched
        if len(matched) > 1:
            if strict:
                labels = [getattr(s, "sink_label", "") for s in matched]
                raise RuntimeError(f"Ambiguous virtual sink keyword {preferred_keyword!r}: {labels}")
            return matched[:1]
        if strict:
            raise RuntimeError(f"Requested virtual sink {preferred_keyword!r} is missing, busy, or muted.")
        # Non-strict fallback only when caller did not request strict isolation
        if not usable:
            raise RuntimeError(f"No idle virtual audio sink available (requested {preferred_keyword!r}).")
        return usable[: max(1, min(len(usable), int(requested_parallel)))]

    if not usable:
        raise RuntimeError("No idle, active, unmuted virtual audio sink available.")

    # Deduplicate by render_index / sink_label
    deduped: list[Any] = []
    seen: set[Any] = set()
    for s in usable:
        key = getattr(s, "render_index", None)
        if key is None:
            key = str(getattr(s, "sink_label", "")).lower()
        if key not in seen:
            seen.add(key)
            deduped.append(s)

    n = max(1, min(int(requested_parallel), len(deduped)))
    return deduped[:n]


class PlaybackProgressTracker:
    """Deterministic state machine for near-end detection, stall recovery, and CDP disconnects.

    All time comparisons use the caller-supplied `now` monotonic clock so tests run instantly
    without sleeps. Crucially, stall timing is INDEPENDENT of `readyState >= 2`, and synthetic
    `+0.25s` nudge seeks NEVER reset `last_progress_wall` or `nudge_count`.
    """

    def __init__(
        self,
        *,
        start_now: float,
        expected_speed: float = 2.0,
        near_end_margin_s: float = 10.0,
        near_end_hold_s: float = 5.0,
        nudge_after_s: float = 20.0,
        nudge_interval_s: float = 20.0,
        max_nudges: int = 2,
        abort_after_s: float = 75.0,
        cdp_disconnect_abort_s: float = 15.0,
    ):
        self.expected_speed = max(0.25, float(expected_speed))
        self.near_end_margin_s = float(near_end_margin_s)
        self.near_end_hold_s = float(near_end_hold_s)
        self.nudge_after_s = float(nudge_after_s)
        self.nudge_interval_s = float(nudge_interval_s)
        self.max_nudges = int(max_nudges)
        self.abort_after_s = float(abort_after_s)
        self.cdp_disconnect_abort_s = float(cdp_disconnect_abort_s)

        self.start_video_ts: float | None = None
        self.prev_video_ts: float | None = None
        self.prev_now: float | None = None
        self.lecture_captured_sec: float = 0.0

        self.last_progress_wall: float = float(start_now)
        self.near_end_since: float | None = None
        self.cdp_error_since: float | None = None

        self.nudge_count: int = 0
        self.last_nudge_wall: float | None = None
        self._nudge_baseline_ts: float | None = None
        self._recovery_streak: int = 0
        self._stalled_active: bool = False

        self.events: list[dict[str, Any]] = []

    def _log_event(
        self,
        kind: str,
        now: float,
        start_wall: float,
        audio_sec: float,
        video_ts: float,
        detail: str = "",
    ) -> None:
        self.events.append(
            {
                "kind": kind,
                "wall_sec": round(max(0.0, now - start_wall), 2),
                "audio_sec": round(max(0.0, audio_sec), 2),
                "video_ts": round(max(0.0, video_ts), 2),
                "detail": detail,
            }
        )

    def reset_for_reseek(self, now: float, start_wall: float, audio_sec: float, new_ts: float = 0.0) -> None:
        """Reset tracking after an intentional `from_start` cloud-resume re-seek."""
        self.start_video_ts = new_ts
        self.prev_video_ts = new_ts
        self.prev_now = now
        self.lecture_captured_sec = 0.0
        self.last_progress_wall = now
        self.near_end_since = None
        self._nudge_baseline_ts = None
        self._recovery_streak = 0
        self._stalled_active = False
        self._log_event("seek", now, start_wall, audio_sec, new_ts, "from_start_reseek")

    def update(
        self,
        now: float,
        *,
        start_wall: float,
        audio_sec: float,
        primary_video: dict[str, Any] | None,
        cdp_ok: bool,
        expected_playing: bool,
        intended_pause: bool = False,
    ) -> dict[str, Any]:
        """Advance state machine by one tick. Returns action dict: continue|nudge|stop|abort."""
        if not cdp_ok:
            if self.cdp_error_since is None:
                self.cdp_error_since = now
                self._log_event(
                    "cdp_hiccup",
                    now,
                    start_wall,
                    audio_sec,
                    self.prev_video_ts or 0.0,
                    "cdp_telemetry_failed",
                )
            elif (now - self.cdp_error_since) >= self.cdp_disconnect_abort_s:
                return {"action": "abort", "stop_reason": "cdp_disconnected", "video_ready": False}
            return {"action": "continue", "stop_reason": None, "video_ready": False}

        if self.cdp_error_since is not None:
            self._log_event(
                "recovered",
                now,
                start_wall,
                audio_sec,
                self.prev_video_ts or 0.0,
                "cdp_reconnected",
            )
            self.cdp_error_since = None

        if primary_video is None:
            stalled_s = now - self.last_progress_wall
            if expected_playing and not intended_pause and stalled_s >= self.abort_after_s:
                return {"action": "abort", "stop_reason": "stalled_buffering", "video_ready": False}
            return {"action": "continue", "stop_reason": None, "video_ready": False}

        video_ts = float(primary_video.get("currentTime", 0.0) or 0.0)
        duration = float(primary_video.get("duration", 0.0) or 0.0)
        paused = bool(primary_video.get("paused", True))
        ended = bool(primary_video.get("ended", False))
        seeking = bool(primary_video.get("seeking", False))
        ready_state = int(primary_video.get("readyState", 0) or 0)
        video_ready = bool(duration > 0 and ready_state >= 2)

        dt = (now - self.prev_now) if (self.prev_now is not None and now > self.prev_now) else 0.0
        dv = (video_ts - self.prev_video_ts) if self.prev_video_ts is not None else 0.0
        step_abs = abs(dv)

        if self.start_video_ts is None and video_ready:
            self.start_video_ts = video_ts

        # Record notable rollbacks / forward jumps
        if self.prev_video_ts is not None and dv < -0.25:
            self._log_event("rollback", now, start_wall, audio_sec, video_ts, f"{self.prev_video_ts:.2f}->{video_ts:.2f}")
        elif self.prev_video_ts is not None and dv > max(5.0, self.expected_speed * max(dt, 1.0) * 3.0):
            self._log_event("jump", now, start_wall, audio_sec, video_ts, f"{self.prev_video_ts:.2f}->{video_ts:.2f}")

        # Accumulate bounded lecture progress only on normal playing forward deltas
        if video_ready and self.prev_video_ts is not None and (not seeking) and (not paused) and 0.0 <= dv <= 25.0:
            self.lecture_captured_sec += dv

        # Evaluate natural forward progress (NEVER let nudge seeks or readyState<2 reset stall clock)
        natural_tick = (
            video_ready
            and (not seeking)
            and (not paused)
            and dv >= 0.08
            and (dt <= 0.0 or (0.1 <= (dv / dt) <= max(4.0, 4.0 * self.expected_speed)))
        )

        if self._nudge_baseline_ts is not None:
            since_nudge = now - (self.last_nudge_wall or 0.0)
            if (
                natural_tick
                and since_nudge >= 1.5
                and video_ts >= (self._nudge_baseline_ts + 0.8)
            ):
                self._recovery_streak += 1
                if self._recovery_streak >= 2:
                    self.last_progress_wall = now
                    self.nudge_count = 0
                    self.last_nudge_wall = None
                    self._nudge_baseline_ts = None
                    self._recovery_streak = 0
                    self._stalled_active = False
                    self._log_event("recovered", now, start_wall, audio_sec, video_ts, "natural_progress_resumed")
            else:
                self._recovery_streak = 0
        else:
            if natural_tick or (self.prev_video_ts is None and video_ready and not paused and not seeking):
                self.last_progress_wall = now
                self._stalled_active = False

        self.prev_video_ts = video_ts
        self.prev_now = now

        # Explicit ended event
        if ended and (now - start_wall) >= 1.5:
            return {"action": "stop", "stop_reason": "video_ended", "video_ready": video_ready, "step_delta": step_abs}

        # Near-end auto-stop (wider 10s margin catches S11 7.72s & S19 6.83s early pauses)
        near_end_zone = duration >= 60.0 and video_ts >= (duration - self.near_end_margin_s)
        if near_end_zone and (paused or step_abs < 0.05):
            if self.near_end_since is None:
                self.near_end_since = now
            elif (now - self.near_end_since) >= self.near_end_hold_s:
                return {"action": "stop", "stop_reason": "video_ended", "video_ready": video_ready, "step_delta": step_abs}
        else:
            self.near_end_since = None

        # Stall recovery & abort — runs INDEPENDENTLY of readyState >= 2!
        if expected_playing and (not intended_pause) and (not ended) and (not near_end_zone):
            stalled_s = now - self.last_progress_wall
            if stalled_s >= self.abort_after_s:
                self._log_event("buffering", now, start_wall, audio_sec, video_ts, f"abort_after_{stalled_s:.1f}s")
                return {
                    "action": "abort",
                    "stop_reason": "stalled_buffering",
                    "video_ready": video_ready,
                    "step_delta": step_abs,
                }
            can_nudge = (
                stalled_s >= self.nudge_after_s
                and self.nudge_count < self.max_nudges
                and (self.last_nudge_wall is None or (now - self.last_nudge_wall) >= self.nudge_interval_s)
            )
            if can_nudge:
                self.nudge_count += 1
                self.last_nudge_wall = now
                if self._nudge_baseline_ts is None:
                    self._nudge_baseline_ts = video_ts
                self._recovery_streak = 0
                self._stalled_active = True
                self._log_event(
                    "nudge",
                    now,
                    start_wall,
                    audio_sec,
                    video_ts,
                    f"nudge_{self.nudge_count}_stalled_{stalled_s:.1f}s_ready_{ready_state}",
                )
                return {
                    "action": "nudge",
                    "stop_reason": None,
                    "nudge_index": self.nudge_count,
                    "stalled_sec": round(stalled_s, 1),
                    "video_ready": video_ready,
                    "step_delta": step_abs,
                }

        return {
            "action": "continue",
            "stop_reason": None,
            "video_ready": video_ready,
            "step_delta": step_abs,
            "natural_tick": natural_tick,
        }


def evaluate_capture_status(
    manifest: dict[str, Any],
    manifest_dir: Path,
    *,
    is_clip_target: bool = False,
) -> dict[str, Any]:
    """Single source of truth for `capture_status`, `audio_ok`, `review_flags`, and `exit_code`."""
    m_dir = Path(manifest_dir).resolve()
    stop_reason = str(manifest.get("stop_reason") or "")
    audio = manifest.get("audio") or {}
    flags: list[str] = []

    raw_mp3 = str(audio.get("out_mp3_path") or "audio.mp3")
    resolved_mp3, _ = resolve_session_relpath(m_dir, raw_mp3)
    if resolved_mp3 is None and (m_dir / "audio.mp3").is_file():
        resolved_mp3 = m_dir / "audio.mp3"

    actual_bytes = resolved_mp3.stat().st_size if (resolved_mp3 is not None and resolved_mp3.is_file()) else 0
    reported_bytes = int(audio.get("file_bytes") or 0)
    effective_bytes = actual_bytes if actual_bytes > 0 else reported_bytes

    audio_ok = True
    if resolved_mp3 is None or not resolved_mp3.is_file():
        audio_ok = False
        flags.append("audio_file_missing")
    elif actual_bytes < 10_000:
        audio_ok = False
        flags.append(f"audio_too_small:{actual_bytes}B")
    if audio.get("writer_error"):
        audio_ok = False
        flags.append("audio_writer_error")
    if audio.get("ffmpeg_returncode") not in (None, 0):
        audio_ok = False
        flags.append(f"ffmpeg_exit_{audio['ffmpeg_returncode']}")
    if audio.get("drain_timeout") is True:
        audio_ok = False
        flags.append("audio_drain_timeout")
    if float(audio.get("dropped_sec") or 0.0) > 2.0:
        audio_ok = False
        flags.append(f"audio_dropped_{audio['dropped_sec']}s")
    if effective_bytes >= 10_000 and audio.get("max_rms") is not None and float(audio.get("max_rms") or 0.0) < 20.0:
        flags.append("audio_near_silent_entire_file")
        if audio.get("silence_alert"):
            audio_ok = False

    if manifest.get("visual_mode") == "fallback_v3" or manifest.get("had_fallback"):
        flags.append("visual_fallback_v3")
    if manifest.get("layout_degraded"):
        flags.append(f"layout_{manifest['layout_degraded']}")

    # Evaluate silence spans (distinguish short intro/outro quiet from mid-lecture silence)
    silence_spans = audio.get("silence_spans") or []
    audio_sec = float(audio.get("audio_sec") or 0.0)
    mid_silence = [
        sp for sp in silence_spans
        if float(sp.get("duration_s") or 0.0) >= 30.0
        and float(sp.get("audio_start_s") or 0.0) > 15.0
        and (audio_sec <= 0 or float(sp.get("audio_end_s") or 0.0) < audio_sec - 20.0)
    ]
    if mid_silence:
        flags.append(f"mid_lecture_silence:{len(mid_silence)}")
    elif audio.get("silence_alert"):
        flags.append("silence_alert_legacy")

    if stop_reason == "empty_room_skipped":
        flags_out = ["empty_room_skipped"]
        for f in flags:
            if f != "audio_file_missing" and not f.startswith("audio_too_small:") and f not in flags_out:
                flags_out.append(f)
        return {
            "capture_status": "review",
            "audio_ok": False,
            "review_flags": flags_out,
            "exit_code": 0,
        }

    if stop_reason == "time_range_clip":
        if bool(audio.get("skipped")):
            flags_out = [f for f in flags if f != "audio_file_missing" and not f.startswith("audio_too_small:")]
            for tag in ("time_range_clip", "audio_skipped"):
                if tag not in flags_out:
                    flags_out.append(tag)
            return {
                "capture_status": "partial",
                "audio_ok": False,
                "review_flags": flags_out,
                "exit_code": 0,
            }
        if audio_ok:
            if "time_range_clip" not in flags:
                flags.append("time_range_clip")
            return {
                "capture_status": "partial",
                "audio_ok": True,
                "review_flags": flags,
                "exit_code": 0,
            }

    if stop_reason in HARD_FAIL_STOP_REASONS or not audio_ok:
        return {
            "capture_status": "failed",
            "audio_ok": audio_ok,
            "review_flags": flags,
            "exit_code": 1,
        }

    if stop_reason == "max_lecture_minutes_reached" or (stop_reason == "max_minutes_reached" and is_clip_target):
        return {
            "capture_status": "partial",
            "audio_ok": audio_ok,
            "review_flags": flags,
            "exit_code": 0,
        }

    if stop_reason in ("keyboard_interrupt", "stop_file"):
        return {
            "capture_status": "partial",
            "audio_ok": audio_ok,
            "review_flags": flags,
            "exit_code": 0,
        }

    if stop_reason == "max_minutes_reached":
        tl = build_timeline(manifest)
        cov_ratio = float((tl.get("coverage") or {}).get("coverage_ratio") or 0.0)
        flags.append("max_minutes_reached")
        return {
            "capture_status": "review" if cov_ratio >= 0.90 else "partial",
            "audio_ok": audio_ok,
            "review_flags": flags,
            "exit_code": 0,
        }

    if stop_reason == "video_ended":
        # Unified audio coverage & sample completeness check (P0-A)
        media_timing = manifest.get("media_timing") or {}
        tl = build_timeline(manifest)
        tl_dur = float(tl.get("duration") or 0.0)
        tl_cov = tl.get("coverage") or {}
        audio_cov = float(tl_cov.get("audio_coverage_ratio") if tl_cov.get("audio_coverage_ratio") is not None else tl_cov.get("coverage_ratio") or 0.0)
        covered_s = float(tl_cov.get("covered_lecture_sec") or 0.0)
        shortfall_s = max(0.0, tl_dur - covered_s) if tl_dur > 0.0 else 0.0

        exp_samples = int(media_timing.get("audio_samples_expected") or audio.get("expected_samples") or 0)
        got_samples = int(media_timing.get("audio_samples_received") or audio.get("received_samples") or 0)
        samples_incomplete = bool(exp_samples > 0 and got_samples < exp_samples)
        if samples_incomplete:
            flags.append(f"audio_samples_incomplete:{got_samples}/{exp_samples}")

        mp3_dur = float(media_timing.get("mp3_duration_s") or audio_sec or 0.0)
        target_dur = float(media_timing.get("target_duration_s") or tl_dur or 0.0)
        # Legacy loopback audio is measured in recording seconds. The timeline
        # above still checks coverage, pauses and seeks in lecture seconds.
        if not media_timing:
            mp3_dur *= float(manifest.get("effective_speed") or 1.0)
        if target_dur > 0.0 and mp3_dur > 0.0 and (target_dur - mp3_dur) > 1.0:
            shortfall_s = max(shortfall_s, target_dur - mp3_dur)
            audio_cov = min(audio_cov, round(max(0.0, mp3_dur / target_dur), 4))

        if shortfall_s > 1.0 and tl_dur > 0.0:
            if audio_cov < 0.90:
                flags.append(f"audio_coverage_partial:{audio_cov:.2f}")
                return {
                    "capture_status": "partial",
                    "audio_ok": audio_ok,
                    "review_flags": flags,
                    "exit_code": 0,
                }
            flags.append(f"audio_coverage_gap:{shortfall_s:.1f}s")
            return {
                "capture_status": "review",
                "audio_ok": audio_ok,
                "review_flags": flags,
                "exit_code": 0,
            }

        if any(f in flags for f in ("visual_fallback_v3", "silence_alert_legacy", "audio_near_silent_entire_file")) or mid_silence or samples_incomplete:
            return {
                "capture_status": "review",
                "audio_ok": audio_ok,
                "review_flags": flags,
                "exit_code": 0,
            }
        return {
            "capture_status": "complete",
            "audio_ok": audio_ok,
            "review_flags": flags,
            "exit_code": 0,
        }

    return {
        "capture_status": "review",
        "audio_ok": audio_ok,
        "review_flags": flags or [f"unknown_stop_reason:{stop_reason}"],
        "exit_code": 0,
    }


def is_session_completed(session_dir: Path) -> bool:
    """Return True iff session holds a verified `complete` recording with real audio on disk."""
    try:
        manifest, m_path, _ = load_session_manifest(Path(session_dir))
    except Exception:
        return False
    res = evaluate_capture_status(manifest, m_path.parent)
    return res["capture_status"] == "complete" and res["audio_ok"] is True


class VersionedRunStore:
    """Manages immutable `runs/<run_id>/` directories and atomic `current.json` pointer updates."""

    @staticmethod
    def make_run_id() -> str:
        return f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    @staticmethod
    def atomic_write_json(path: Path, data: dict[str, Any]) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        return path

    @staticmethod
    def prepare_run_dir(session_dir: Path, run_id: str, *, create_sheets: bool = True) -> Path:
        run_dir = Path(session_dir) / "runs" / run_id
        subdirs = ("slides", "blackboard", "sheets") if create_sheets else ("slides", "blackboard")
        for sub in subdirs:
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        return run_dir

    @staticmethod
    def promote_run(
        session_dir: Path,
        run_id: str,
        capture_status: str,
        *,
        manifest_rel: str | None = None,
        force: bool = False,
    ) -> bool:
        """Atomically update `current.json` without ever clobbering a healthier versioned or legacy run."""
        s_dir = Path(session_dir).resolve()
        ptr_path = s_dir / "current.json"
        rel = (manifest_rel or f"runs/{run_id}/manifest.json").replace("\\", "/")
        target_manifest = (s_dir / rel).resolve()
        if not target_manifest.is_relative_to(s_dir) or not target_manifest.is_file():
            return False

        # Verify all referenced artifacts exist before switching pointer for non-failed runs
        if not force and capture_status in ("complete", "review", "partial"):
            try:
                t_data = json.loads(target_manifest.read_text(encoding="utf-8-sig"))
                if str(t_data.get("stop_reason") or "") != "empty_room_skipped":
                    a_rel = str((t_data.get("audio") or {}).get("out_mp3_path") or "audio.mp3")
                    a_path, _ = resolve_session_relpath(target_manifest.parent, a_rel)
                    if a_path is None or not a_path.is_file():
                        return False
                for sl in t_data.get("slides") or []:
                    sp, _ = resolve_session_relpath(target_manifest.parent, str(sl.get("path") or ""))
                    if sp is None or not sp.is_file():
                        return False
                for sh_list in (t_data.get("sheets") or {}).values():
                    if isinstance(sh_list, list):
                        for shp in sh_list:
                            sr, _ = resolve_session_relpath(target_manifest.parent, str(shp or ""))
                            if sr is None or not sr.is_file():
                                return False
            except Exception:
                return False

        new_rank = STATUS_RANK.get(capture_status, 0)
        legacy_path = s_dir / "manifest.json"
        if not force and (ptr_path.is_file() or legacy_path.is_file()):
            try:
                if ptr_path.is_file():
                    old = json.loads(ptr_path.read_text(encoding="utf-8-sig"))
                    old_rank = STATUS_RANK[old["capture_status"]]
                else:
                    legacy = json.loads(legacy_path.read_text(encoding="utf-8-sig"))
                    if not isinstance(legacy, dict) or not legacy.keys() & {"audio", "slides", "stop_reason"}:
                        raise ValueError("Unrecognized legacy manifest")
                    old_rank = STATUS_RANK[evaluate_capture_status(legacy, s_dir)["capture_status"]]
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                # Unknown state must not let a failed or partial attempt replace a usable recording.
                old_rank = STATUS_RANK["review"]
            if new_rank < old_rank:
                return False

        VersionedRunStore.atomic_write_json(
            ptr_path,
            {
                "run_id": run_id,
                "capture_status": capture_status,
                "manifest_path": rel,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            },
        )
        return True
