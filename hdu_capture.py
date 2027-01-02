"""Unified CLI for HDU Smart Classroom lecture capture, direct MP4 ingest & offline review.

Core workflow subcommands:
  launch      Open isolated 1920x1080 Chrome/Edge with occlusion-disable flags & CDP port.
  fetch       Read lecture MP4 byte ranges, rescue time ranges, or fetch full streams (default --no-sheets).
  pack        Export clean PDF/JPG/PNG/overview sheets & <=9.8MB audio for Gemini/NotebookLM.
  link-notes  Link/bundle cited HD slides, boards & cited-only review.html#t= into notes/.
  clean       Pure-stdlib lifecycle cleanup (staging/slim/archive, dry-run & Recycle Bin default).

Advanced / fallback / audit subcommands:
  handoff     Close headed Chrome gracefully & relaunch its play-center URL in headless mode.
  ingest      Process authorized local PPT/teacher MP4 files natively (no browser needed).
  record      Fallback silent virtual-sink audio (MP3) + background PPT/BB capture.
  sheets      Rebuild 3x2 contact sheets from an existing session folder (--clean optional).
  status      Inspect virtual audio sinks, running CDP browser telemetry, and recent sessions.
  audit       Offline read-only course health audit (pure stdlib + optional ffprobe/ffmpeg).
  timeline    Build segmented dual-time timeline & offline review.html player (pure stdlib).
  read-plan   Build audio windowing & representative slide reading plan (pure stdlib).
  check-notes Validate notes, evidence.jsonl, read plans, links & claim strength (pure stdlib).

Recording leaves Windows audio settings unchanged.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from core.audit import audit_course, resolve_session_relpath
from core.capture_state import (
    PlaybackProgressTracker,
    VersionedRunStore,
    allocate_worker_sinks,
    evaluate_capture_status,
    is_session_completed,
    resolve_single_session_policy,
)
from core.notes_check import build_read_plan, check_notes
from core.timeline import build_timeline, format_mmss, generate_review_html, load_session_manifest
from core.video_ingest import DEFAULT_AUDIO_BITRATE

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CDP_PORT = 9229
DEFAULT_PROFILE_DIR = PROJECT_ROOT / "browser_profile"
SESSIONS_DIR = PROJECT_ROOT / "sessions"
__version__ = "3.3.0"


def _parse_clock_seconds(token: str) -> float:
    """Parse SS, MM:SS, or HH:MM:SS timestamp into non-negative seconds."""
    raw = str(token or "").strip()
    parts = raw.split(":")
    if len(parts) == 1:
        val = float(parts[0])
    elif len(parts) == 2:
        val = int(parts[0]) * 60.0 + float(parts[1])
    elif len(parts) == 3:
        val = int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    else:
        raise ValueError(f"Invalid timestamp: {token!r}")
    if val < 0.0:
        raise ValueError(f"Negative timestamp not allowed: {token!r}")
    return val


def parse_time_range(spec: str) -> tuple[float, float]:
    """Parse 'MM:SS-MM:SS' (or 'HH:MM:SS-HH:MM:SS') into `(start_s, end_s)`."""
    raw = str(spec or "").strip()
    if "-" not in raw:
        raise ValueError(f"Expected START-END format for --time-range, got {spec!r}")
    left, right = raw.split("-", 1)
    t_s = _parse_clock_seconds(left)
    t_e = _parse_clock_seconds(right)
    if t_e <= t_s:
        raise ValueError(f"--time-range end ({t_e:.1f}s) must exceed start ({t_s:.1f}s)")
    return (t_s, t_e)


def _sanitize_url_for_log(raw_url: str) -> str:
    """Strip query strings and tokens before printing any URL to logs."""
    try:
        from urllib.parse import urlsplit

        p = urlsplit(str(raw_url or ""))
        frag = p.fragment.split("?", 1)[0] if p.fragment else ""
        base = f"{p.scheme}://{p.netloc}{p.path}" if p.netloc else p.path
        return f"{base}#{frag}" if frag else base
    except Exception:
        return "<url>"


def _is_session_completed(session_dir: Path) -> bool:
    """Return True if a session folder holds a verified complete recording with real audio."""
    return is_session_completed(session_dir)


def _sink_matches_label(target_label: str | None, sink_label: str, keyword: str) -> bool:
    if not target_label:
        return False
    tl = target_label.lower().strip()
    sl = sink_label.lower().strip()
    kw = keyword.lower().strip()
    return tl == sl or (kw and kw in tl) or (sl and sl in tl)


def _build_target_keywords(primary_sink, *, strict: bool = False) -> list[str]:
    kws = [primary_sink.sink_label, primary_sink.keyword]
    if strict:
        return list(dict.fromkeys(k for k in kws if k))
    from audio.loopback_recorder import list_virtual_sinks

    for s in list_virtual_sinks():
        if s.keyword not in kws:
            kws.append(s.keyword)
    return list(dict.fromkeys(k for k in kws if k))


def _pick_primary_video(videos: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not videos:
        return None
    playing = [v for v in videos if not v.get("paused", True) and v.get("duration", 0) > 0]
    if playing:
        return max(playing, key=lambda v: v.get("duration", 0))
    return max(videos, key=lambda v: v.get("duration", 0))


def _sanitize_select_info(sel: dict[str, Any] | None) -> dict[str, Any]:
    """Strip query strings from URLs before logging select_hdu_session output."""
    if not isinstance(sel, dict):
        return {}
    clean = dict(sel)
    for k in ("beforeUrl", "url", "afterUrl"):
        val = clean.get(k)
        if isinstance(val, str) and "?" in val:
            clean[k] = val.split("?", 1)[0] + "?<redacted>"
    return clean


def _relpath_str(path: Path | str, base_dir: Path) -> str:
    try:
        return Path(path).resolve().relative_to(base_dir.resolve()).as_posix()
    except Exception:
        return Path(path).as_posix()


def _rebuild_sheets(session_dir: Path, manifest: dict[str, Any], *, clean: bool = False) -> dict[str, list[str]]:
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


def _css_rect_to_viewport_px(
    img_size: tuple[int, int],
    telemetry: dict[str, Any],
    rect_css: dict[str, float],
) -> tuple[int, int, int, int]:
    """Map CSS `<video>` rect directly to CDP screenshot viewport pixel coords."""
    win_w, win_h = img_size
    dpr = float(telemetry.get("dpr", 1.0) or 1.0)
    x1 = max(0, min(win_w - 1, int(round(float(rect_css["x"]) * dpr))))
    y1 = max(0, min(win_h - 1, int(round(float(rect_css["y"]) * dpr))))
    x2 = max(x1 + 1, min(win_w, int(round((float(rect_css["x"]) + float(rect_css["w"])) * dpr))))
    y2 = max(y1 + 1, min(win_h, int(round((float(rect_css["y"]) + float(rect_css["h"])) * dpr))))
    return (x1, y1, x2, y2)


def cmd_launch(args: argparse.Namespace) -> int:
    from browser.cdp_bridge import launch_hdu_browser

    sink = None
    try:
        from audio.loopback_recorder import pick_idle_virtual_sink

        sink = pick_idle_virtual_sink(preferred_keyword=args.sink or None)
    except Exception as exc:
        print(f"[INFO] No virtual audio sink found ({exc}); online `fetch` works without virtual audio sinks.", flush=True)
    extra_origins = [o.strip() for o in args.extra_origin if o.strip()] if args.extra_origin else None
    proc = launch_hdu_browser(
        url=args.url,
        browser=args.browser,
        port=args.port,
        profile_dir=Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR,
        window_size=(args.width, args.height),
        extra_origins=extra_origins,
        headless=args.headless,
        no_sandbox=args.no_sandbox,
    )
    print(f"Launched {args.browser} (pid={proc.pid}, cdp_port={args.port}, headless={args.headless})", flush=True)
    if sink is not None:
        print(f"Target silent virtual sink: {sink.sink_label} (idle={sink.idle}, peak={sink.peak:.4f})", flush=True)
    print("\n下一步操作指引：", flush=True)
    if args.headless:
        print("  1. 已启动无窗口模式。确认项目浏览器的登录状态后可运行 fetch 或 record。", flush=True)
        print("  2. 登录失效时，用可见窗口按页面提示完成验证。", flush=True)
    else:
        print("  1. 优先沿用专用浏览器的登录状态。需要验证时按页面提示操作。", flush=True)
        print("  2. 在课程首页用 fetch --auto-open-course 指定课程和节次，或先打开对应播放页。", flush=True)
        print("  3. 如需录制播放过程，record 默认使用教师1、双屏、2.0x，可按实际播放情况调整。", flush=True)
        print("  4. 使用可见窗口截图录制时保持窗口展开，后台运行可用 --handoff-headless。", flush=True)
    print("  通过 fetch --help 查看 MP4 采集选项，或通过 record --help 查看录制选项。", flush=True)
    if args.wait:
        print(f"[INFO] Waiting for browser process (pid={proc.pid}) to stay alive...", flush=True)
        try:
            proc.wait()
        except KeyboardInterrupt:
            print("\n[INFO] Wait interrupted; closing wait loop.", flush=True)
    return 0


def parse_session_list(spec: str) -> list[int]:
    """Parse session spec like '37,38,39' or '01,3-5,3' into unique ordered ints."""
    result: list[int] = []
    seen: set[int] = set()
    for part in str(spec or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            bounds = tok.split("-", 1)
            a, b = int(bounds[0].strip()), int(bounds[1].strip())
            step = 1 if b >= a else -1
            for n in range(a, b + step, step):
                if n not in seen:
                    seen.add(n)
                    result.append(n)
        else:
            n = int(tok)
            if n not in seen:
                seen.add(n)
                result.append(n)
    if not result:
        raise ValueError(f"Empty session list specification: {spec!r}")
    return result


def _compute_effective_speed(sync_points: list[dict[str, Any]], fallback_speed: float) -> float:
    active_rates = [
        float(sp["playbackRate"])
        for sp in sync_points
        if not sp.get("paused") and float(sp.get("playbackRate", 0) or 0) > 0
    ]
    if active_rates:
        return float(statistics.median(active_rates))
    all_rates = [
        float(sp["playbackRate"])
        for sp in sync_points
        if float(sp.get("playbackRate", 0) or 0) > 0
    ]
    if all_rates:
        return float(statistics.median(all_rates))
    return float(fallback_speed)


def _record_single_session(
    args: argparse.Namespace,
    cdp,
    target: dict[str, Any],
    session_name: str,
    session_dir: Path,
    sink,
    target_kws: list[str],
    active_backend: str,
    from_start: bool,
    stop_file: Path | None,
    hwnd: int | None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Capture one lecture session using an already-connected CDP client."""
    from audio.loopback_recorder import VirtualLoopbackRecorder
    from vision.blackboard import BlackboardTracker
    from vision.slide_dedup import (
        SlideDeduplicator,
        classify_dual_videos,
        detect_ppt_roi_fallback,
        trim_ppt_margins,
    )
    from vision.win32_capture import (
        WindowHealthMonitor,
        capture_window_pil,
        cdp_video_rect_to_window_px,
        find_browser_hwnd,
    )

    use_versioned = not bool(getattr(args, "legacy_flat", False))
    actual_run_id = run_id or VersionedRunStore.make_run_id()
    if use_versioned:
        artifact_dir = VersionedRunStore.prepare_run_dir(session_dir, actual_run_id)
    else:
        artifact_dir = session_dir
        for sub in ("slides", "blackboard", "sheets"):
            (artifact_dir / sub).mkdir(parents=True, exist_ok=True)

    slides_dir = artifact_dir / "slides"
    bb_dir = artifact_dir / "blackboard"
    audio_path = artifact_dir / "audio.mp3"
    manifest_path = artifact_dir / "manifest.json"
    attempt_path = artifact_dir / "attempt.json"

    recorder = VirtualLoopbackRecorder(
        out_mp3_path=audio_path,
        sink=sink,
        silence_guard_seconds=args.silence_guard,
    )
    dedup = SlideDeduplicator(out_dir=slides_dir, ink_debounce_frames=2)
    bb_tracker = None if args.no_blackboard else BlackboardTracker(out_dir=bb_dir)
    health = WindowHealthMonitor(frozen_seconds=15.0, min_bad_frames=3)

    start_wall = time.monotonic()
    tracker = PlaybackProgressTracker(
        start_now=start_wall,
        expected_speed=float(args.speed),
        near_end_margin_s=10.0,
        near_end_hold_s=5.0,
        nudge_after_s=20.0,
        nudge_interval_s=20.0,
        max_nudges=2,
        abort_after_s=75.0,
        cdp_disconnect_abort_s=15.0,
    )

    sync_points: list[dict[str, Any]] = []
    last_cap_wall = 0.0
    last_sync_wall = 0.0
    last_report_wall = start_wall
    cap_interval = 1.0 / max(0.1, float(args.fps))
    max_sec = float(args.max_minutes) * 60.0
    max_lecture_sec = float(getattr(args, "max_lecture_minutes", 0.0) or 0.0) * 60.0
    cloud_resume_reseek_done = False
    is_hdu_target = "course.hdu.edu.cn" in str(target.get("url") or "")
    stop_reason = "completed"
    layout_degraded: str | None = None
    captured_frames = 0
    last_sink_state: dict[str, Any] = {}
    last_tel: dict[str, Any] = {}
    player_config: dict[str, Any] = {}
    recorder_started = False
    strict_sink = bool(getattr(args, "strict_sink", False))

    try:
        # Step 1: Fail-closed sink hook check BEFORE waiting/playing
        last_sink_state = cdp.install_audio_sink_hook(target_kws, strict=strict_sink)
        print(
            f"[INFO] [{session_name}] Audio sink hook: target={last_sink_state.get('targetLabel')} "
            f"bound={last_sink_state.get('boundCount')} blocked={last_sink_state.get('blockedCount')} "
            f"err={last_sink_state.get('lastError')}",
            flush=True,
        )
        sink_mismatch = bool(
            last_sink_state.get("targetLabel")
            and not _sink_matches_label(last_sink_state.get("targetLabel"), sink.sink_label, sink.keyword)
        )
        if last_sink_state.get("lastError") or (strict_sink and sink_mismatch):
            err_msg = last_sink_state.get("lastError") or f"sink_mismatch:{last_sink_state.get('targetLabel')}!={sink.sink_label}"
            print(f"[ERROR] [{session_name}] Fail-closed audio routing blocked: {err_msg}", flush=True)
            stop_reason = "sink_error"
            raise RuntimeError(f"audio_sink_error:{err_msg}")

        # Step 2: Ensure `<video>` metadata and HDU player controls are mounted (B3)
        req_videos = 2 if args.layout == "双屏" else 1
        vid_ok = cdp.wait_for_videos(timeout=45.0, require_ready=True, wait_hdu_ui=True, min_videos=req_videos)
        if not vid_ok:
            # Graceful single-stream classroom detection (e.g. S02-style rooms with only 1 <video>)
            if req_videos >= 2 and cdp.wait_for_videos(timeout=5.0, require_ready=True, wait_hdu_ui=True, min_videos=1):
                layout_degraded = "single_video_only"
                print(
                    f"[WARN] [{session_name}] Requested dual video, but only 1 video stream mounted; "
                    "continuing with layout_degraded=single_video_only.",
                    flush=True,
                )
            else:
                stop_reason = "video_not_ready"
                print(f"[ERROR] [{session_name}] Video element did not become ready within timeout.", flush=True)
                raise RuntimeError("video_not_ready")

        if args.auto_config:
            player_config = cdp.configure_hdu_player(
                speed=args.speed,
                channel=args.channel,
                layout=args.layout,
                from_start=from_start,
            )
            print(f"[INFO] [{session_name}] Player config: {player_config}", flush=True)

        def _is_cfg_verified(cfg: dict[str, Any]) -> bool:
            if not args.auto_config:
                return True
            if is_hdu_target:
                return bool(
                    cfg.get("hduUiDetected")
                    and cfg.get("channelVerified", cfg.get("channelClicked"))
                    and cfg.get("speedVerified", True)
                )
            return bool(
                cfg.get("hduUiDetected")
                or cfg.get("speedVerified")
                or any(abs(float(r) - float(args.speed)) <= 0.05 for r in (cfg.get("videoRates") or []))
            )

        config_applied = _is_cfg_verified(player_config)
        config_retries = 0
        last_retry_wall = time.monotonic()

        print(
            f"[INFO] [{session_name}] run={actual_run_id}, HWND={hwnd}, backend={active_backend}, "
            f"fps={args.fps}, max={args.max_minutes}m, max_lecture={getattr(args, 'max_lecture_minutes', 0.0)}m, "
            f"from_start={from_start}",
            flush=True,
        )

        recorder.start()
        recorder_started = True
        print(
            f"[INFO] [{session_name}] Silent recording started on '{sink.sink_label}' -> {audio_path}",
            flush=True,
        )

        if args.auto_play:
            play_res = cdp.set_playback_state(True)
            print(f"[INFO] [{session_name}] Auto-play: {play_res}", flush=True)
            if from_start:
                time.sleep(1.5)
                try:
                    post_tel = cdp.get_player_telemetry()
                    post_primary = _pick_primary_video(post_tel.get("videos", [])) if post_tel else None
                    if post_primary and float(post_primary.get("currentTime", 0.0) or 0.0) > 15.0:
                        print(
                            f"[INFO] [{session_name}] Cloud resume jumped to "
                            f"{float(post_primary['currentTime']):.1f}s; re-seeking all videos to 0.",
                            flush=True,
                        )
                        cdp.evaluate(
                            "document.querySelectorAll('video').forEach(v => { try { v.currentTime = 0; } catch(_e) {} });",
                            await_promise=False,
                        )
                        tracker.reset_for_reseek(time.monotonic(), start_wall, 0.0, 0.0)
                        time.sleep(0.5)
                except Exception as exc:
                    print(f"[WARN] [{session_name}] Cloud-resume guard check failed: {exc}", flush=True)

        while True:
            now = time.monotonic()
            wall_elapsed = now - start_wall
            if wall_elapsed >= max_sec:
                stop_reason = "max_minutes_reached"
                break
            if stop_file and stop_file.exists():
                stop_reason = "stop_file"
                break

            cdp_ok = True
            try:
                tel = cdp.get_player_telemetry()
                last_tel = tel
                last_sink_state = tel.get("sinkState") or last_sink_state
            except Exception as exc:
                cdp_ok = False
                tel = last_tel
                print(f"[WARN] CDP telemetry hiccup: {exc}", flush=True)

            primary = _pick_primary_video(tel.get("videos", [])) if tel else None
            paused = bool(primary.get("paused", True)) if primary else False
            ended = bool(primary.get("ended", False)) if primary else False
            video_ts = float(primary.get("currentTime", 0.0)) if primary else wall_elapsed * float(args.speed)
            playback_rate = float(primary.get("playbackRate", args.speed)) if primary else float(args.speed)
            duration = float(primary.get("duration", 0.0)) if primary else 0.0
            video_frames = int(primary.get("totalVideoFrames", 0) or 0) if primary else None
            live_audio = recorder.get_live_stats()

            # Delayed cloud-resume re-seek guard within first 25s
            if (
                cdp_ok
                and primary
                and duration > 0
                and int(primary.get("readyState", 0) or 0) >= 2
                and from_start
                and not cloud_resume_reseek_done
                and wall_elapsed <= 25.0
                and (
                    (tracker.prev_video_ts is not None and (video_ts - tracker.prev_video_ts) > 25.0)
                    or (tracker.prev_video_ts is None and video_ts > 20.0)
                )
            ):
                cloud_resume_reseek_done = True
                print(
                    f"[INFO] [{session_name}] Delayed cloud resume jumped to {video_ts:.1f}s "
                    f"(wall={wall_elapsed:.1f}s); re-seeking all videos to 0.",
                    flush=True,
                )
                try:
                    cdp.evaluate(
                        "document.querySelectorAll('video').forEach(v => { try { v.currentTime = 0; } catch(_e) {} });",
                        await_promise=False,
                    )
                except Exception as exc:
                    print(f"[WARN] [{session_name}] Delayed re-seek failed: {exc}", flush=True)
                tracker.reset_for_reseek(now, start_wall, live_audio["audio_sec"], 0.0)
                time.sleep(0.4)
                continue

            step = tracker.update(
                now,
                start_wall=start_wall,
                audio_sec=live_audio["audio_sec"],
                primary_video=primary if cdp_ok else None,
                cdp_ok=cdp_ok,
                expected_playing=bool(args.auto_play or not paused),
                intended_pause=False,
            )
            video_ready = bool(step.get("video_ready", False))
            video_progressing = bool(step.get("natural_tick", False))

            if step["action"] in ("stop", "abort"):
                stop_reason = str(step["stop_reason"])
                if step["action"] == "abort":
                    print(f"[ERROR] [{session_name}] Aborting cleanly: {stop_reason}", flush=True)
                else:
                    print(
                        f"[INFO] [{session_name}] Reached end of video ({video_ts:.1f}/{duration:.1f}s); stopping cleanly.",
                        flush=True,
                    )
                break
            if step["action"] == "nudge":
                print(
                    f"[WARN] [{session_name}] Playback stalled at {video_ts:.1f}s for {step['stalled_sec']:.0f}s; "
                    f"nudging playback (#{step['nudge_index']})...",
                    flush=True,
                )
                try:
                    cdp.evaluate(
                        "document.querySelectorAll('video').forEach(v => { try { "
                        "const t = v.currentTime || 0; "
                        "if (Number.isFinite(v.duration) && t + 0.3 < v.duration) v.currentTime = t + 0.25; "
                        "v.play().catch(()=>{}); } catch(_e) {} });",
                        await_promise=False,
                    )
                except Exception as exc:
                    print(f"[WARN] [{session_name}] Stall nudge failed: {exc}", flush=True)

            # Self-healing retry if initial cold-start config ran before HDU controls settled
            if (
                args.auto_config
                and not config_applied
                and config_retries < 4
                and primary
                and duration > 0
                and (now - last_retry_wall) >= 3.0
            ):
                config_retries += 1
                last_retry_wall = now
                last_sink_state = cdp.install_audio_sink_hook(target_kws, strict=strict_sink)
                player_config = cdp.configure_hdu_player(
                    speed=args.speed,
                    channel=args.channel,
                    layout=args.layout,
                    from_start=False,
                )
                config_applied = _is_cfg_verified(player_config)
                print(f"[INFO] [{session_name}] Retry #{config_retries} player config: {player_config}", flush=True)

            recorder.set_playback_active(bool(primary) and (not paused) and (not ended))

            if (now - last_sync_wall) >= 2.0:
                audio_stats_live = recorder.get_live_stats()
                sync_points.append(
                    {
                        "wall_sec": round(wall_elapsed, 2),
                        "audio_sec": audio_stats_live["audio_sec"],
                        "video_currentTime": round(video_ts, 2),
                        "duration": round(duration, 2),
                        "playbackRate": round(playback_rate, 2),
                        "paused": paused,
                        "ended": ended,
                    }
                )
                last_sync_wall = now

            if max_lecture_sec > 0 and tracker.lecture_captured_sec >= max_lecture_sec:
                stop_reason = "max_lecture_minutes_reached"
                break

            if (now - last_cap_wall) >= cap_interval:
                last_cap_wall = now
                if active_backend == "cdp":
                    try:
                        win_img = cdp.capture_screenshot_pil("png")
                        cap_meta = {"status": "ok", "size": list(win_img.size)}
                        rect_mapper = _css_rect_to_viewport_px
                    except Exception as exc:
                        win_img = None
                        cap_meta = {"status": f"cdp_screenshot_failed:{exc}"}
                        rect_mapper = _css_rect_to_viewport_px
                else:
                    if not hwnd:
                        hwnd = find_browser_hwnd(
                            root_pid=args.browser_pid,
                            title_substr=args.title_match or target.get("title") or "",
                        )
                    win_img, cap_meta = capture_window_pil(hwnd) if hwnd else (None, {"status": "no_hwnd"})
                    rect_mapper = cdp_video_rect_to_window_px

                ppt_crop = None
                cam_crop = None

                if win_img is not None:
                    vids = tel.get("videos", []) if tel else []
                    mapped_boxes = []
                    for v in vids:
                        rc = v.get("rectCss") or {}
                        if rc.get("w", 0) >= 80 and rc.get("h", 0) >= 60:
                            box = rect_mapper(win_img.size, tel, rc)
                            mapped_boxes.append((v, box))
                    ppt_box, cam_box = classify_dual_videos(win_img, mapped_boxes) if mapped_boxes else (None, None)
                    if ppt_box is not None:
                        ppt_box = trim_ppt_margins(ppt_box)
                        ppt_crop = win_img.crop(ppt_box)
                    else:
                        fallback_box = detect_ppt_roi_fallback(win_img)
                        ppt_crop = win_img.crop(fallback_box)
                    if cam_box is not None:
                        cam_crop = win_img.crop(cam_box)

                health.update(
                    capture_status=cap_meta.get("status", "unknown"),
                    roi_img=ppt_crop,
                    audio_active=(not paused and not ended),
                    paused=paused,
                    video_frames=video_frames,
                    video_progressing=video_progressing,
                    capture_backend=active_backend,
                    now=now,
                )

                if ppt_crop is not None and cap_meta.get("status") == "ok" and video_ready:
                    captured_frames += 1
                    ev = dedup.process_frame(ppt_crop, lecture_ts=video_ts)
                    if ev == "flip" and bb_tracker is not None:
                        bb_tracker.flush_on_slide_flip()
                    if bb_tracker is not None and cam_crop is not None:
                        bb_tracker.process_frame(cam_crop, lecture_ts=video_ts)

            if (now - last_report_wall) >= 15.0:
                st = recorder.get_live_stats()
                print(
                    f"  [{wall_elapsed:6.1f}s] video={format_mmss(video_ts)}/{format_mmss(duration)} "
                    f"rate={playback_rate:.2g}x paused={paused} rms={st['recent_rms']:.0f} "
                    f"slides={len(dedup.records)+1} visual={health.visual_mode}",
                    flush=True,
                )
                last_report_wall = now

            time.sleep(0.15)
    except KeyboardInterrupt:
        stop_reason = "keyboard_interrupt"
        print(f"\n[INFO] [{session_name}] Interrupted by user, finalizing session...")
    except RuntimeError as exc:
        if stop_reason not in ("sink_error", "video_not_ready"):
            stop_reason = f"runtime_error:{exc}"
    finally:
        if args.auto_pause:
            try:
                cdp.set_playback_state(False)
            except Exception:
                pass
        audio_stats = recorder.stop() if recorder_started else recorder.get_live_stats()
        slide_records = dedup.finalize()
        bb_records = bb_tracker.finalize() if bb_tracker is not None else []

    # Normalize paths inside manifest to relative POSIX paths (portable across Windows/WSL!)
    audio_stats = dict(audio_stats)
    audio_stats["out_mp3_path"] = _relpath_str(audio_path, artifact_dir) if audio_path.exists() else "audio.mp3"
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

    effective_speed = _compute_effective_speed(sync_points, fallback_speed=float(args.speed))
    lecture_captured_sec_rounded = round(tracker.lecture_captured_sec, 2)
    is_clip_target = bool(getattr(args, "current_page", False)) and max_sec < 600.0
    manifest: dict[str, Any] = {
        "schema_version": "2.4.0",
        "run_id": actual_run_id if use_versioned else "legacy",
        "course": args.course,
        "session": session_name,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stop_reason": stop_reason,
        "layout_degraded": layout_degraded,
        "speed_hint": float(args.speed),
        "effective_speed": round(effective_speed, 3),
        "lecture_captured_sec": lecture_captured_sec_rounded,
        "player_config": player_config,
        "capture_backend": active_backend,
        "visual_mode": health.visual_mode,
        "had_fallback": health.had_fallback,
        "fallback_reason": health.fallback_reason,
        "visual_anomalies": health.anomalies,
        "captured_frames": captured_frames,
        "audio": audio_stats,
        "sink_state": last_sink_state,
        "slides": slide_dicts,
        "blackboard": bb_dicts,
        "events": tracker.events,
        "sync_points": sync_points,
    }
    if bool(getattr(args, "sheets", True)):
        sheets = _rebuild_sheets(artifact_dir, manifest)
        manifest["sheets"] = sheets
    else:
        sheets = {"ppt_sheets": [], "bb_sheets": []}
        manifest["sheets"] = sheets

    verdict = evaluate_capture_status(manifest, artifact_dir, is_clip_target=is_clip_target)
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
        "visual_mode": health.visual_mode,
        "effective_speed": manifest["effective_speed"],
        "lecture_captured_sec": lecture_captured_sec_rounded,
        "audio_sec": audio_stats.get("audio_sec", 0.0),
        "sink_label": audio_stats.get("sink_label"),
        "slides": len(slide_dicts),
        "blackboard": len(bb_dicts),
        "manifest_path": _relpath_str(manifest_path, session_dir),
    }
    VersionedRunStore.atomic_write_json(attempt_path, attempt_record)

    if use_versioned:
        promoted = VersionedRunStore.promote_run(
            session_dir, actual_run_id, verdict["capture_status"]
        )
        manifest["promoted_to_current"] = promoted

    size_mb = audio_stats.get("file_bytes", 0) / (1024.0 * 1024.0)
    print(f"\n=== Session Summary ({session_name} | run={actual_run_id}) ===")
    print(f"  Artifact dir : {artifact_dir}")
    print(f"  Status       : {verdict['capture_status']} (stop={stop_reason}, audio_ok={verdict['audio_ok']}, exit={verdict['exit_code']})")
    print(f"  Speed        : hint={float(args.speed):.2g}x, effective={effective_speed:.2f}x")
    print(f"  Visual mode  : {health.visual_mode} (had_fallback={health.had_fallback}, reason={health.fallback_reason})")
    print(
        f"  Audio MP3    : {audio_path} ({size_mb:.2f} MB, {audio_stats.get('audio_sec', 0):.1f}s, "
        f"dropped={audio_stats.get('dropped_sec', 0):.2f}s, max_rms={audio_stats.get('max_rms', 0):.0f})"
    )
    print(f"  Slides saved : {len(slide_dicts)} -> {len(sheets['ppt_sheets'])} PPT sheet(s)")
    print(f"  Blackboard   : {len(bb_dicts)} -> {len(sheets['bb_sheets'])} BB sheet(s)")
    if verdict["review_flags"]:
        print(f"  Flags        : {verdict['review_flags']}")
    return manifest


def cmd_handoff(args: argparse.Namespace) -> int:
    from browser.cdp_bridge import handoff_to_headless

    prof_dir = Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR
    proc, active_url = handoff_to_headless(
        port=args.port,
        url_match=args.url_match,
        browser=args.browser,
        profile_dir=prof_dir,
        window_size=(args.width, args.height),
        url_override=args.url or None,
        no_sandbox=args.no_sandbox,
    )
    print(f"Handed off to headless {args.browser} (pid={proc.pid}, cdp_port={args.port})", flush=True)
    print(f"Active URL: {_sanitize_url_for_log(active_url)}", flush=True)
    if args.wait:
        print(f"[INFO] Waiting for headless browser process (pid={proc.pid})...", flush=True)
        try:
            proc.wait()
        except KeyboardInterrupt:
            print("\n[INFO] Wait interrupted.", flush=True)
    return 0


def _run_parallel_queue(
    args: argparse.Namespace,
    session_nums: list[int],
    play_url_override: str,
    prof_dir: Path,
    stop_file: Path | None,
    batch_run_id: str,
) -> int:
    """Split --sessions across N headless windows + N isolated virtual-sink subprocesses."""
    from audio.loopback_recorder import list_virtual_sinks
    from browser.cdp_bridge import (
        CDPClient,
        close_browser_target,
        close_cdp_browser,
        create_browser_window_target,
        find_page_target,
        handoff_to_headless,
    )

    out_root = Path(args.out_root) if args.out_root else SESSIONS_DIR
    course_dir = out_root / args.course
    course_dir.mkdir(parents=True, exist_ok=True)
    queue_manifest_path = course_dir / "queue_manifest.json"

    skipped_set: set[int] = set()
    pending_sessions: list[int] = []
    for s_num in session_nums:
        s_dir = course_dir / f"S{s_num:02d}"
        if args.resume and _is_session_completed(s_dir):
            skipped_set.add(s_num)
        else:
            pending_sessions.append(s_num)

    if skipped_set:
        print(f"[INFO] [RESUME] Skipping completed session(s): {sorted(skipped_set)}", flush=True)
    if not pending_sessions:
        print("[INFO] [RESUME] All requested sessions are already completed.", flush=True)
        return 0

    all_sinks = list_virtual_sinks()
    req_parallel = max(1, min(8, int(args.parallel)))
    try:
        selected_sinks = allocate_worker_sinks(all_sinks, min(req_parallel, len(pending_sessions)))
    except RuntimeError as exc:
        print(f"[ERROR] Cannot allocate idle virtual sinks: {exc}", file=sys.stderr, flush=True)
        return 1

    n_workers = len(selected_sinks)
    if n_workers < 2:
        print(
            f"[WARN] Requested --parallel {req_parallel}, but idle_sinks={len(selected_sinks)} "
            f"and pending_sessions={len(pending_sessions)}; falling back to --parallel 1.",
            flush=True,
        )
        return -1

    proc = None
    spawned_headless = False
    url_match = args.url_match
    extra_targets: list[dict[str, Any]] = []
    extra_origins = [o.strip() for o in args.extra_origin if o.strip()] if args.extra_origin else None

    try:
        if args.handoff_headless or args.headless_url or play_url_override:
            override = args.headless_url or play_url_override or None
            if override:
                url_match = ""
            # Pre-install worker 0's sink hook on about:blank BEFORE navigating!
            proc, active_url = handoff_to_headless(
                port=args.port,
                url_match=args.url_match,
                browser=args.browser,
                profile_dir=prof_dir,
                window_size=(args.width, args.height),
                url_override=override,
                extra_origins=extra_origins,
                no_sandbox=args.no_sandbox,
                sink_keywords=[selected_sinks[0].sink_label, selected_sinks[0].keyword],
            )
            spawned_headless = True
            print(
                f"[INFO] [PARALLEL-{n_workers}] Headless browser ready (pid={proc.pid}, port={args.port}, url={_sanitize_url_for_log(active_url)})",
                flush=True,
            )
        else:
            active_url = str(find_page_target(port=args.port, url_match=url_match, wait_seconds=12.0).get("url") or "")

        tgt1 = find_page_target(port=args.port, url_match=url_match, wait_seconds=15.0)
        play_url = str(tgt1.get("url") or active_url)
        worker_targets: list[dict[str, Any]] = [tgt1]

        c1 = CDPClient(tgt1["webSocketDebuggerUrl"], timeout=12.0)
        try:
            c1.enable_page()
            c1.install_audio_sink_hook([selected_sinks[0].sink_label, selected_sinks[0].keyword], strict=True)
        finally:
            c1.close()

        for i in range(1, n_workers):
            tgt_i = create_browser_window_target(
                args.port,
                play_url,
                width=args.width,
                height=args.height,
                wait_seconds=15.0,
                sink_keywords=[selected_sinks[i].sink_label, selected_sinks[i].keyword],
            )
            extra_targets.append(tgt_i)
            worker_targets.append(tgt_i)

        buckets = [pending_sessions[i::n_workers] for i in range(n_workers)]
        summary_parts = [
            f"W{i + 1} ({selected_sinks[i].sink_label}): {buckets[i]}" for i in range(n_workers)
        ]
        print(f"[INFO] [PARALLEL-{n_workers}] run={batch_run_id} | " + " | ".join(summary_parts), flush=True)

        def build_child_cmd(target_id: str, sink_label: str, bucket: list[int]) -> list[str]:
            cmd = [
                sys.executable,
                str(Path(__file__).resolve()),
                "record",
                "--course", args.course,
                "--sessions", ",".join(str(n) for n in bucket),
                "--parallel", "1",
                "--no-queue-manifest",
                "--child-worker",
                "--strict-sink",
                "--run-id", batch_run_id,
                "--target-id", target_id,
                "--sink", sink_label,
                "--capture-backend", "cdp",
                "--port", str(args.port),
                "--profile-dir", str(prof_dir),
                "--width", str(args.width),
                "--height", str(args.height),
                "--speed", str(args.speed),
                "--channel", args.channel,
                "--layout", args.layout,
                "--max-minutes", str(args.max_minutes),
                "--max-lecture-minutes", str(args.max_lecture_minutes),
                "--fps", str(args.fps),
                "--silence-guard", str(args.silence_guard),
            ]
            if args.out_root:
                cmd.extend(["--out-root", str(args.out_root)])
            if args.no_blackboard:
                cmd.append("--no-blackboard")
            if getattr(args, "legacy_flat", False):
                cmd.append("--legacy-flat")
            if not args.auto_config:
                cmd.append("--no-auto-config")
            if not args.auto_play:
                cmd.append("--no-auto-play")
            if not args.auto_pause:
                cmd.append("--no-auto-pause")
            if args.from_start is True:
                cmd.append("--from-start")
            elif args.from_start is False:
                cmd.append("--no-from-start")
            if args.resume:
                cmd.append("--resume")
            if args.no_sandbox:
                cmd.append("--no-sandbox")
            if stop_file:
                cmd.extend(["--stop-file", str(stop_file)])
            return cmd

        procs = []
        for i in range(n_workers):
            if i > 0:
                time.sleep(4.0)
            procs.append(
                subprocess.Popen(build_child_cmd(worker_targets[i]["id"], selected_sinks[i].sink_label, buckets[i]))
            )
        rcs = [p.wait() for p in procs]
        print(f"[INFO] [PARALLEL-{n_workers}] Workers exited: {rcs}", flush=True)

        # Merge ONLY this batch's attempt results so stale manifests NEVER mask a select_failed!
        results: list[dict[str, Any]] = []
        any_failed = False
        for s_num in session_nums:
            s_name = f"S{s_num:02d}"
            s_dir = course_dir / s_name
            if s_num in skipped_set:
                results.append(
                    {
                        "session": s_name,
                        "attempt_status": "skipped_existing",
                        "status": "skipped_existing",
                        "capture_status": "complete",
                    }
                )
                continue

            attempt_path = s_dir / "runs" / batch_run_id / "attempt.json"
            sel_err_path = s_dir / f"select_error_{batch_run_id}.json"
            legacy_m_path = s_dir / "manifest.json"
            if attempt_path.is_file():
                rec = json.loads(attempt_path.read_text(encoding="utf-8-sig"))
                rec["status"] = "ok" if rec.get("exit_code") == 0 else "failed"
                if rec.get("exit_code") != 0:
                    any_failed = True
                results.append(rec)
            elif sel_err_path.is_file():
                err_data = json.loads(sel_err_path.read_text(encoding="utf-8-sig"))
                any_failed = True
                results.append(
                    {
                        "session": s_name,
                        "attempt_status": "select_failed",
                        "status": "select_failed",
                        "capture_status": "failed",
                        "error": err_data.get("error"),
                    }
                )
            elif getattr(args, "legacy_flat", False) and legacy_m_path.is_file():
                m = json.loads(legacy_m_path.read_text(encoding="utf-8-sig"))
                st_ok = int(m.get("exit_code", 0)) == 0
                if not st_ok:
                    any_failed = True
                results.append(
                    {
                        "session": s_name,
                        "attempt_status": "recorded" if st_ok else "failed",
                        "status": "ok" if st_ok else "failed",
                        "capture_status": m.get("capture_status", "review"),
                        "stop_reason": m.get("stop_reason"),
                        "visual_mode": m.get("visual_mode"),
                        "effective_speed": m.get("effective_speed"),
                        "audio_sec": m.get("audio", {}).get("audio_sec", 0.0),
                    }
                )
            else:
                any_failed = True
                results.append(
                    {
                        "session": s_name,
                        "attempt_status": "missing_manifest",
                        "status": "missing_manifest",
                        "capture_status": "failed",
                    }
                )

        queue_data: dict[str, Any] = {
            "course": args.course,
            "run_id": batch_run_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "requested_sessions": session_nums,
            "parallel_workers": n_workers,
            "capture_backend": "cdp",
            "speed_hint": float(args.speed),
            "worker_exit_codes": rcs,
            "results": results,
        }
        VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
        print(f"\n=== Parallel Queue Manifest saved: {queue_manifest_path} ===", flush=True)
        return 0 if (all(rc == 0 for rc in rcs) and not any_failed) else 1
    finally:
        for tgt_i in extra_targets:
            if tgt_i.get("id"):
                close_browser_target(args.port, tgt_i["id"])
        if spawned_headless and not args.keep_browser:
            print(f"[INFO] [PARALLEL-{n_workers}] Closing spawned headless browser cleanly...", flush=True)
            close_cdp_browser(port=args.port, profile_dir=prof_dir, wait_seconds=8.0)
            if proc is not None:
                try:
                    proc.wait(timeout=4.0)
                except Exception:
                    pass


def cmd_record(args: argparse.Namespace) -> int:
    from audio.loopback_recorder import pick_idle_virtual_sink
    from browser.cdp_bridge import (
        CDPClient,
        close_cdp_browser,
        find_page_target,
        handoff_to_headless,
        open_hdu_course_play_center,
    )
    from vision.win32_capture import find_browser_hwnd

    if not args.session and not args.sessions:
        print("[ERROR] Must specify either --session or --sessions.", file=sys.stderr)
        return 2

    session_nums = parse_session_list(args.sessions) if args.sessions else None
    batch_run_id = str(getattr(args, "run_id", "") or VersionedRunStore.make_run_id())
    stop_file = Path(args.stop_file) if args.stop_file else None
    is_child = bool(getattr(args, "child_worker", False))
    # Only the parent process may initialize/clear stop_file (B6)!
    if stop_file and stop_file.exists() and not is_child:
        stop_file.unlink()

    prof_dir = Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR
    out_root = Path(args.out_root) if args.out_root else SESSIONS_DIR
    play_url_override = ""

    if args.auto_open_course and not args.headless_url and not args.target_id:
        play_url_override = open_hdu_course_play_center(port=args.port, course_keyword=args.course)
        print(f"[INFO] Auto-opened course '{args.course}' play-center URL.", flush=True)

    if args.parallel >= 2 and session_nums and len(session_nums) >= 2 and not args.target_id:
        par_rc = _run_parallel_queue(args, session_nums, play_url_override, prof_dir, stop_file, batch_run_id)
        if par_rc >= 0:
            return par_rc

    # Select sink BEFORE headless launch so the hook can be installed on about:blank pre-navigation (B1)!
    strict_sink = bool(getattr(args, "strict_sink", False))
    sink = pick_idle_virtual_sink(preferred_keyword=args.sink or None, strict=strict_sink)
    target_kws = _build_target_keywords(sink, strict=strict_sink)

    spawned_headless = False
    url_match = args.url_match
    proc = None

    if (args.handoff_headless or args.headless_url or play_url_override) and not args.target_id:
        extra_origins = [o.strip() for o in args.extra_origin if o.strip()] if args.extra_origin else None
        override = args.headless_url or play_url_override or None
        if override:
            url_match = ""
        proc, active_url = handoff_to_headless(
            port=args.port,
            url_match=args.url_match,
            browser=args.browser,
            profile_dir=prof_dir,
            window_size=(args.width, args.height),
            url_override=override,
            extra_origins=extra_origins,
            no_sandbox=args.no_sandbox,
            sink_keywords=target_kws,
        )
        spawned_headless = True
        print(
            f"[INFO] Headless browser ready (pid={proc.pid}, port={args.port}, url={_sanitize_url_for_log(active_url)})",
            flush=True,
        )

    print(
        f"[INFO] Connecting CDP on port {args.port} (url_match='{url_match}', target_id='{args.target_id}')...",
        flush=True,
    )
    target = find_page_target(
        port=args.port,
        url_match=url_match,
        wait_seconds=15.0,
        target_id=args.target_id,
    )
    cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=10.0)
    is_hdu_target = "course.hdu.edu.cn" in str(target.get("url") or "")

    try:
        cdp.enable_page()
        if not spawned_headless and not is_child:
            init_tel = {}
            try:
                init_tel = cdp.get_player_telemetry()
            except Exception:
                init_tel = {}
            reuse_label = (init_tel.get("sinkState") or {}).get("targetLabel")
            if not args.sink and reuse_label:
                sink = pick_idle_virtual_sink(reuse_label=reuse_label, strict=strict_sink)
                target_kws = _build_target_keywords(sink, strict=strict_sink)
        print(
            f"[INFO] Selected virtual sink: {sink.sink_label} "
            f"(idle={sink.idle}, peak={sink.peak:.4f}, strict={strict_sink})",
            flush=True,
        )

        if spawned_headless or is_child:
            hwnd = None
            active_backend = "cdp"
        else:
            hwnd = find_browser_hwnd(
                root_pid=args.browser_pid,
                title_substr=args.title_match or target.get("title") or "",
            )
            if not hwnd:
                hwnd = find_browser_hwnd(root_pid=args.browser_pid)
            active_backend = args.capture_backend
            if active_backend == "auto":
                active_backend = "printwindow" if hwnd else "cdp"

        if session_nums is None:
            session_dir = Path(args.session_dir) if args.session_dir else (out_root / args.course / args.session)
            policy = resolve_single_session_policy(
                args.session,
                is_hdu_target=is_hdu_target,
                current_page=bool(getattr(args, "current_page", False)),
                from_start_flag=args.from_start,
            )
            if policy["require_select"] and policy["session_num"] is not None:
                print(
                    f"[INFO] Verifying/selecting HDU session S{policy['session_num']:02d} (pass --current-page to skip)...",
                    flush=True,
                )
                sel = cdp.select_hdu_session(int(policy["session_num"]), wait_seconds=35.0)
                print(f"[INFO] Selected session: {_sanitize_select_info(sel)}", flush=True)

            manifest = _record_single_session(
                args=args,
                cdp=cdp,
                target=target,
                session_name=args.session,
                session_dir=session_dir,
                sink=sink,
                target_kws=target_kws,
                active_backend=active_backend,
                from_start=bool(policy["from_start"]),
                stop_file=stop_file,
                hwnd=hwnd,
                run_id=batch_run_id,
            )
            return int(manifest.get("exit_code", 0))

        course_dir = out_root / args.course
        course_dir.mkdir(parents=True, exist_ok=True)
        queue_manifest_path = course_dir / "queue_manifest.json"
        queue_data: dict[str, Any] = {
            "course": args.course,
            "run_id": batch_run_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "requested_sessions": session_nums,
            "parallel_workers": 1,
            "capture_backend": active_backend,
            "speed_hint": float(args.speed),
            "results": [],
        }
        from_start = True if args.from_start is None else bool(args.from_start)
        had_failure = False
        if not spawned_headless:
            cdp.wait_for_videos(timeout=35.0, require_ready=False, wait_hdu_ui=True)
        for s_num in session_nums:
            if stop_file and stop_file.exists():
                print("[INFO] stop_file detected; stopping queue before next session.", flush=True)
                break
            s_name = f"S{s_num:02d}"
            s_dir = course_dir / s_name
            sel_err_path = s_dir / f"select_error_{batch_run_id}.json"
            if args.resume and _is_session_completed(s_dir):
                print(f"[RESUME] Skipping already-completed session {s_name}.", flush=True)
                queue_data["results"].append(
                    {
                        "session": s_name,
                        "attempt_status": "skipped_existing",
                        "status": "skipped_existing",
                        "capture_status": "complete",
                    }
                )
                if not args.no_queue_manifest:
                    VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
                continue
            print(f"\n[QUEUE] Switching to session {s_name}...", flush=True)
            try:
                sel = cdp.select_hdu_session(s_num, wait_seconds=35.0)
                print(f"[QUEUE] Selected {s_name}: {_sanitize_select_info(sel)}", flush=True)
            except Exception as exc:
                had_failure = True
                print(f"[ERROR] Failed to select {s_name}: {exc}", flush=True)
                s_dir.mkdir(parents=True, exist_ok=True)
                err_payload = {
                    "run_id": batch_run_id,
                    "session": s_name,
                    "status": "select_failed",
                    "error": str(exc),
                }
                VersionedRunStore.atomic_write_json(sel_err_path, err_payload)
                VersionedRunStore.atomic_write_json(s_dir / "select_error.json", err_payload)
                queue_data["results"].append(
                    {
                        "session": s_name,
                        "attempt_status": "select_failed",
                        "status": "select_failed",
                        "capture_status": "failed",
                        "error": str(exc),
                    }
                )
                if not args.no_queue_manifest:
                    VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
                continue

            manifest = _record_single_session(
                args=args,
                cdp=cdp,
                target=target,
                session_name=s_name,
                session_dir=s_dir,
                sink=sink,
                target_kws=target_kws,
                active_backend=active_backend,
                from_start=from_start,
                stop_file=stop_file,
                hwnd=hwnd,
                run_id=batch_run_id,
            )
            exit_rc = int(manifest.get("exit_code", 0))
            if exit_rc != 0:
                had_failure = True
            queue_data["results"].append(
                {
                    "session": s_name,
                    "attempt_status": "recorded" if exit_rc == 0 else "failed",
                    "status": "ok" if exit_rc == 0 else "failed",
                    "capture_status": manifest.get("capture_status"),
                    "stop_reason": manifest.get("stop_reason"),
                    "visual_mode": manifest.get("visual_mode"),
                    "effective_speed": manifest.get("effective_speed"),
                    "lecture_captured_sec": manifest.get("lecture_captured_sec", 0.0),
                    "audio_sec": manifest.get("audio", {}).get("audio_sec", 0.0),
                    "sink_label": manifest.get("audio", {}).get("sink_label"),
                    "slides": len(manifest.get("slides", [])),
                    "blackboard": len(manifest.get("blackboard", [])),
                }
            )
            if not args.no_queue_manifest:
                VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
            if manifest.get("stop_reason") in ("keyboard_interrupt", "stop_file"):
                break
        if not args.no_queue_manifest:
            print(f"\n=== Queue Manifest saved: {queue_manifest_path} ===", flush=True)
        return 1 if had_failure else 0
    finally:
        cdp.close()
        if spawned_headless and not args.keep_browser:
            print("[INFO] Closing spawned headless browser cleanly...", flush=True)
            close_cdp_browser(port=args.port, profile_dir=prof_dir, wait_seconds=8.0)
            try:
                proc.wait(timeout=3.0)
            except Exception:
                pass


def cmd_ingest(args: argparse.Namespace) -> int:
    from core.video_ingest import ingest_lecture_videos

    ppt_video = Path(args.ppt_video) if args.ppt_video else None
    teacher_video = Path(args.teacher_video) if args.teacher_video else None
    videos = [Path(v) for v in (args.video or [])]
    if ppt_video is None and teacher_video is None and not videos:
        print("[ERROR] Must supply --ppt-video, --teacher-video, or --video.", file=sys.stderr)
        return 2

    out_root = Path(args.out_root) if args.out_root else SESSIONS_DIR
    session_dir = Path(args.session_dir) if args.session_dir else (out_root / args.course / args.session)

    manifest = ingest_lecture_videos(
        course=args.course,
        session_name=args.session,
        session_dir=session_dir,
        ppt_video=ppt_video,
        teacher_video=teacher_video,
        videos=videos or None,
        fps=float(args.fps),
        bb_fps=float(args.bb_fps),
        audio_source=args.audio_source,
        audio_bitrate=args.audio_bitrate,
        trim_ppt_margins_flag=bool(args.trim_ppt_margins),
        no_blackboard=bool(args.no_blackboard),
        max_lecture_minutes=float(args.max_lecture_minutes),
        capture_backend="video_ingest",
        run_id=str(getattr(args, "run_id", "") or "") or None,
        legacy_flat=bool(args.legacy_flat),
        videos_kept=not bool(args.delete_source_videos),
        build_sheets=bool(getattr(args, "sheets", True)),
    )

    rc = int(manifest.get("exit_code", 0))
    if args.delete_source_videos and rc == 0:
        for p in ([ppt_video, teacher_video] + videos):
            if p is not None and p.is_file():
                try:
                    p.unlink()
                    print(f"[INFO] Deleted source video: {p.name}", flush=True)
                except OSError as exc:
                    print(f"[WARN] Could not delete source video {p.name}: {exc}", flush=True)
    return rc


def _fetch_single_session(
    args: argparse.Namespace,
    cdp,
    session_name: str,
    session_dir: Path,
    run_id: str,
) -> dict[str, Any]:
    """Download authorized MP4 stream(s) from the active player tab, ingest, and clean up temp MP4s."""
    import shutil
    from concurrent.futures import ThreadPoolExecutor

    from core.video_ingest import download_media_file, ingest_lecture_videos

    use_versioned = not bool(getattr(args, "legacy_flat", False))
    keep_videos = bool(getattr(args, "keep_videos", False))

    req_videos = 2 if args.layout == "双屏" else 1
    vid_ok = cdp.wait_for_videos(timeout=35.0, require_ready=False, wait_hdu_ui=False, min_videos=req_videos)
    if not vid_ok and req_videos >= 2:
        vid_ok = cdp.wait_for_videos(timeout=5.0, require_ready=False, wait_hdu_ui=False, min_videos=1)
    if not vid_ok:
        err_payload = {
            "run_id": run_id,
            "session": session_name,
            "attempt_status": "failed",
            "capture_status": "failed",
            "stop_reason": "video_not_ready",
            "audio_ok": False,
            "exit_code": 1,
        }
        attempt_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
        attempt_dir.mkdir(parents=True, exist_ok=True)
        VersionedRunStore.atomic_write_json(attempt_dir / "attempt.json", err_payload)
        print(f"[ERROR] [{session_name}] No ready <video> element found.", flush=True)
        return err_payload

    if args.auto_config:
        cfg = cdp.configure_hdu_player(
            speed=None,
            channel=args.channel,
            layout=args.layout,
            from_start=False,
        )
        print(f"[INFO] [{session_name}] Player config: {cfg}", flush=True)
        if cfg.get("layoutClicked") or cfg.get("fluentDisabled"):
            time.sleep(1.0)

    # Keep playback paused before inspecting sources
    try:
        cdp.set_playback_state(False)
    except Exception:
        pass

    media = cdp.get_media_sources()
    raw_videos = media.get("videos") or []
    seen_srcs: set[str] = set()
    unique_videos: list[dict[str, Any]] = []
    for v in raw_videos:
        src = str(v.get("src") or "").strip()
        if not src or src in seen_srcs:
            continue
        seen_srcs.add(src)
        unique_videos.append(v)

    invalid = [
        v for v in unique_videos
        if v.get("isBlob") or v.get("isHls") or not str(v.get("src") or "").startswith(("http://", "https://"))
    ]
    if not unique_videos or invalid:
        reason = "no_video_src" if not unique_videos else "non_direct_mp4_stream"
        err_payload = {
            "run_id": run_id,
            "session": session_name,
            "attempt_status": "failed",
            "capture_status": "failed",
            "stop_reason": reason,
            "audio_ok": False,
            "exit_code": 1,
            "stream_count": len(unique_videos),
        }
        attempt_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
        attempt_dir.mkdir(parents=True, exist_ok=True)
        VersionedRunStore.atomic_write_json(attempt_dir / "attempt.json", err_payload)
        print(
            f"[ERROR] [{session_name}] Stream is not a direct MP4 URL ({reason}); "
            "fall back to `hdu_capture.py record` for this session.",
            flush=True,
        )
        return err_payload

    # Cap at 2 streams (PPT + teacher) and verify course header when on HDU
    selected_videos = unique_videos[:2]
    urls = [str(v["src"]) for v in selected_videos]
    page_origin = str(media.get("origin") or "")
    header_txt = str(media.get("header") or "").strip()
    if (
        "course.hdu.edu.cn" in page_origin
        and not bool(getattr(args, "current_page", False))
        and header_txt
        and args.course not in header_txt
    ):
        err_payload = {
            "run_id": run_id,
            "session": session_name,
            "attempt_status": "failed",
            "capture_status": "failed",
            "stop_reason": "course_mismatch",
            "audio_ok": False,
            "exit_code": 1,
        }
        attempt_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
        attempt_dir.mkdir(parents=True, exist_ok=True)
        VersionedRunStore.atomic_write_json(attempt_dir / "attempt.json", err_payload)
        print(f"[ERROR] [{session_name}] Active course header does not match '{args.course}'.", flush=True)
        return err_payload

    referer = (page_origin or "https://course.hdu.edu.cn/").rstrip("/") + "/"
    ua = str(media.get("userAgent") or "Mozilla/5.0")
    # Build per-URL headers strictly isolated by origin (never concatenate cookies across hosts!)
    headers_by_url: dict[str, dict[str, str]] = {}
    for u_item in urls:
        uh: dict[str, str] = {"User-Agent": ua, "Referer": referer}
        c_val = ""
        if hasattr(cdp, "get_cookies_for_url"):
            c_val = cdp.get_cookies_for_url(u_item)
        elif hasattr(cdp, "get_cookie_header"):
            c_val = cdp.get_cookie_header([u_item])
        if c_val:
            uh["Cookie"] = c_val
        headers_by_url[u_item] = uh

    tmp_dir = session_dir / f".tmp_fetch_{run_id}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    downloaded_paths: list[Path] = []
    stream_mode = str(getattr(args, "stream_mode", "sparse") or "sparse").lower()
    dl_workers = max(1, int(getattr(args, "download_workers", 2)))
    ppt_interval_s = max(0.5, float(getattr(args, "ppt_interval", 6.0)))
    max_bb_frames = max(0, int(getattr(args, "max_bb_frames", 75)))

    try:
        # Mode 1: zero-redundancy HTTP multipart/byteranges MP4 unpacking (default)
        fallback_reason: str | None = None
        if stream_mode == "sparse" and not keep_videos:
            from core.mp4_sparse import SparseUnsupportedError, ingest_sparse_streams

            raw_tr = str(getattr(args, "time_range", "") or "").strip()
            parsed_tr = parse_time_range(raw_tr) if raw_tr else None
            skip_empty = not bool(getattr(args, "no_empty_room_skip", False))
            no_audio_flag = bool(getattr(args, "no_audio", False))
            no_fallback = bool(getattr(args, "no_full_fallback", False))

            try:
                return ingest_sparse_streams(
                    course=args.course,
                    session_name=session_name,
                    session_dir=session_dir,
                    stream_urls=urls,
                    headers=headers_by_url,
                    ppt_interval_s=ppt_interval_s,
                    max_bb_frames=max_bb_frames,
                    audio_source=args.audio_source,
                    audio_bitrate=args.audio_bitrate,
                    trim_ppt_margins_flag=bool(args.trim_ppt_margins),
                    no_blackboard=bool(args.no_blackboard),
                    max_lecture_minutes=float(args.max_lecture_minutes),
                    workers=dl_workers,
                    run_id=run_id,
                    legacy_flat=not use_versioned,
                    skip_empty_room=skip_empty,
                    time_range=parsed_tr,
                    no_audio=no_audio_flag,
                    build_sheets=bool(getattr(args, "sheets", False)),
                )
            except SparseUnsupportedError as exc:
                if no_fallback or parsed_tr is not None:
                    reason = "sparse_unsupported_no_fallback" if no_fallback else "sparse_unsupported_time_range"
                    err_payload = {
                        "run_id": run_id,
                        "session": session_name,
                        "attempt_status": "failed",
                        "capture_status": "failed",
                        "stop_reason": reason,
                        "audio_ok": False,
                        "exit_code": 1,
                        "error": str(exc)[:300],
                    }
                    attempt_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
                    attempt_dir.mkdir(parents=True, exist_ok=True)
                    VersionedRunStore.atomic_write_json(attempt_dir / "attempt.json", err_payload)
                    print(f"[ERROR] [{session_name}] Sparse unavailable ({exc}); fallback disabled.", flush=True)
                    return err_payload
                fallback_reason = f"sparse_unsupported:{str(exc)[:180]}"
                print(
                    f"[WARN] [{session_name}] Sparse multi-range unavailable ({exc}); "
                    "falling back to smart download.",
                    flush=True,
                )
                stream_mode = "smart"

        # Mode 2: smart / ppt-only (use visual classification when moov is available, never size alone!)
        skipped_teacher_url: str | None = None
        selected_for_full = selected_videos
        if stream_mode in ("smart", "ppt-only") and len(selected_videos) == 2 and not keep_videos:
            from core.mp4_sparse import (
                fetch_mp4_moov,
                head_content_length,
                parse_moov_tracks,
                probe_sparse_audio_loudness,
                probe_sparse_stream_role,
            )

            classified: list[tuple[float, int, dict[str, Any], dict[str, Any] | None]] = []
            for v in selected_videos:
                v_url = str(v["src"])
                vh = headers_by_url[v_url]
                sz = 0
                sc = 0.0
                parsed_tracks: dict[str, Any] | None = None
                try:
                    sz = head_content_length(v_url, vh, timeout=20.0)
                    mv, _ = fetch_mp4_moov(v_url, vh, sz, timeout=25.0)
                    parsed_tracks = parse_moov_tracks(mv)
                    if parsed_tracks.get("video"):
                        ri = probe_sparse_stream_role(v_url, parsed_tracks["video"], vh)
                        sc = float(ri.get("ppt_score") or 0.0)
                except Exception:
                    sc = 0.0
                classified.append((sc, -sz, v, parsed_tracks))

            # If visual role scores differ meaningfully, trust visual PPT classification; else fallback to size
            if any(c[0] > 0.0 for c in classified):
                classified.sort(key=lambda item: (item[0], item[1]), reverse=True)
            else:
                classified.sort(key=lambda item: item[1], reverse=True)

            _, neg_ppt_sz, ppt_v, ppt_tracks = classified[0]
            _, neg_tea_sz, tea_v, _ = classified[1]
            ppt_sz = -neg_ppt_sz
            tea_sz = -neg_tea_sz

            if ppt_sz > 0 and tea_sz > 0:
                if stream_mode == "ppt-only":
                    selected_for_full = [ppt_v]
                    print(
                        f"[INFO] [{session_name}] ppt-only mode: selected PPT stream "
                        f"({ppt_sz / 1048576.0:.1f} MiB), skipping {tea_sz / 1048576.0:.1f} MiB stream.",
                        flush=True,
                    )
                else:
                    ppt_has_speech = False
                    try:
                        if ppt_tracks and ppt_tracks.get("audio"):
                            p_loud = probe_sparse_audio_loudness(
                                str(ppt_v["src"]), ppt_tracks["audio"], headers_by_url[str(ppt_v["src"])], workers=min(2, dl_workers)
                            )
                            ppt_has_speech = bool(p_loud.get("has_speech"))
                    except Exception:
                        ppt_has_speech = False
                    if ppt_has_speech:
                        selected_for_full = [ppt_v]
                        skipped_teacher_url = str(tea_v["src"])
                        print(
                            f"[INFO] [{session_name}] smart mode: PPT stream ({ppt_sz / 1048576.0:.1f} MiB) "
                            f"has speech; skipping full download of {tea_sz / 1048576.0:.1f} MiB teacher stream.",
                            flush=True,
                        )
                    else:
                        print(
                            f"[INFO] [{session_name}] smart mode: PPT stream lacks confirmed speech; "
                            "downloading both streams.",
                            flush=True,
                        )

        print(
            f"[INFO] [{session_name}] Downloading {len(selected_for_full)} stream(s) to temporary folder...",
            flush=True,
        )
        targets = [
            (str(v["src"]), tmp_dir / f"stream_{i}.mp4", f"stream_{i} ({v.get('videoWidth', 0)}x{v.get('videoHeight', 0)})")
            for i, v in enumerate(selected_for_full)
        ]
        fallback_bytes = 0
        if len(targets) == 1:
            u0, p0, lbl0 = targets[0]
            dl_res = download_media_file(
                u0,
                p0,
                headers=headers_by_url[u0],
                timeout=float(args.download_timeout),
                label=lbl0,
                connections=dl_workers,
            )
            fallback_bytes += int((dl_res or {}).get("file_bytes") or (p0.stat().st_size if p0.is_file() else 0))
            downloaded_paths = [p0]
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [
                    pool.submit(
                        download_media_file,
                        u,
                        p,
                        headers=headers_by_url[u],
                        timeout=float(args.download_timeout),
                        label=lbl,
                        connections=dl_workers,
                    )
                    for u, p, lbl in targets
                ]
                for (_, p_dst, _), fut in zip(targets, futs):
                    dl_res = fut.result()
                    fallback_bytes += int((dl_res or {}).get("file_bytes") or (p_dst.stat().st_size if p_dst.is_file() else 0))
            downloaded_paths = [p for _, p, _ in targets]

        effective_no_bb = bool(args.no_blackboard) or (stream_mode == "ppt-only")
        manifest = ingest_lecture_videos(
            course=args.course,
            session_name=session_name,
            session_dir=session_dir,
            videos=downloaded_paths,
            fps=float(args.fps),
            bb_fps=float(args.bb_fps),
            audio_source=args.audio_source,
            audio_bitrate=args.audio_bitrate,
            trim_ppt_margins_flag=bool(args.trim_ppt_margins),
            no_blackboard=effective_no_bb or (skipped_teacher_url is not None),
            max_lecture_minutes=float(args.max_lecture_minutes),
            capture_backend="direct_mp4",
            run_id=run_id,
            legacy_flat=not use_versioned,
            videos_kept=keep_videos,
            build_sheets=bool(getattr(args, "sheets", False)),
        )

        if fallback_reason is not None:
            manifest["had_fallback"] = True
            manifest["fallback_reason"] = fallback_reason
            manifest["fallback_bytes"] = int(fallback_bytes)
            artifact_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
            if (artifact_dir / "manifest.json").is_file():
                VersionedRunStore.atomic_write_json(artifact_dir / "manifest.json", manifest)

        # In smart mode, supplement blackboard keyframes sparsely from the skipped teacher stream
        if skipped_teacher_url and not effective_no_bb and int(manifest.get("exit_code", 0)) == 0:
            try:
                from core.mp4_sparse import extract_sparse_blackboard_from_url
                from core.video_ingest import _rebuild_sheets as _rebuild_v3_sheets

                artifact_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
                bb_dir = artifact_dir / "blackboard"
                flip_times = [float(s.get("t_start", 0.0)) for s in (manifest.get("slides") or [])[1:]]
                max_dur = float(args.max_lecture_minutes) * 60.0 if float(args.max_lecture_minutes) > 0 else 0.0
                bb_recs, bb_wire, bb_meta = extract_sparse_blackboard_from_url(
                    skipped_teacher_url,
                    headers_by_url[skipped_teacher_url],
                    bb_dir,
                    flip_times,
                    max_bb_frames=max_bb_frames,
                    workers=dl_workers,
                    max_duration_s=max_dur,
                )
                if bb_recs:
                    bb_dicts = []
                    for b in bb_recs:
                        d = b.to_dict()
                        d["raw_path"] = _relpath_str(d["raw_path"], artifact_dir)
                        d["enhanced_path"] = _relpath_str(d["enhanced_path"], artifact_dir)
                        bb_dicts.append(d)
                    manifest["blackboard"] = bb_dicts
                    if bool(getattr(args, "sheets", False)):
                        manifest["sheets"] = _rebuild_v3_sheets(artifact_dir, manifest)
                    else:
                        manifest["sheets"] = {"ppt_sheets": [], "bb_sheets": []}
                    manifest.setdefault("source_media", {})["teacher"] = bb_meta
                    manifest["source_media"]["sparse_bb_bytes"] = int(bb_wire)
                    VersionedRunStore.atomic_write_json(artifact_dir / "manifest.json", manifest)
                    print(
                        f"[INFO] [{session_name}] Sparse blackboard added {len(bb_dicts)} frame(s) "
                        f"({bb_wire / 1048576.0:.2f} MiB).",
                        flush=True,
                    )
            except Exception as bb_exc:
                print(f"[WARN] [{session_name}] Sparse blackboard skipped: {bb_exc}", flush=True)

        if keep_videos and int(manifest.get("exit_code", 0)) == 0:
            artifact_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
            videos_dir = artifact_dir / "videos"
            videos_dir.mkdir(parents=True, exist_ok=True)
            for p in downloaded_paths:
                if p.is_file():
                    shutil.move(str(p), str(videos_dir / p.name))
            print(f"[INFO] [{session_name}] Kept source MP4(s) in {videos_dir}", flush=True)

        return manifest
    except Exception as exc:
        err_payload = {
            "run_id": run_id,
            "session": session_name,
            "attempt_status": "failed",
            "capture_status": "failed",
            "stop_reason": f"fetch_error:{type(exc).__name__}",
            "audio_ok": False,
            "exit_code": 1,
            "error": str(exc)[:300],
        }
        attempt_dir = (session_dir / "runs" / run_id) if use_versioned else session_dir
        attempt_dir.mkdir(parents=True, exist_ok=True)
        VersionedRunStore.atomic_write_json(attempt_dir / "attempt.json", err_payload)
        print(f"[ERROR] [{session_name}] Fetch/ingest failed: {exc}", flush=True)
        return err_payload
    finally:
        # Release temporary downloads after each session.
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            print(f"[INFO] [{session_name}] Cleaned temp download directory.", flush=True)


def cmd_fetch(args: argparse.Namespace) -> int:
    from browser.cdp_bridge import (
        CDPClient,
        close_cdp_browser,
        find_page_target,
        handoff_to_headless,
        open_hdu_course_play_center,
    )

    if not args.session and not args.sessions:
        print("[ERROR] Must specify either --session or --sessions.", file=sys.stderr)
        return 2

    raw_time_range = str(getattr(args, "time_range", "") or "").strip()
    no_audio_flag = bool(getattr(args, "no_audio", False))
    if no_audio_flag and not raw_time_range:
        print("[ERROR] --no-audio requires --time-range.", file=sys.stderr)
        return 2
    if raw_time_range:
        if args.sessions:
            print("[ERROR] --time-range cannot be combined with --sessions.", file=sys.stderr)
            return 2
        if float(getattr(args, "max_lecture_minutes", 0.0) or 0.0) > 0.0:
            print("[ERROR] --time-range cannot be combined with --max-lecture-minutes.", file=sys.stderr)
            return 2
        if bool(getattr(args, "keep_videos", False)):
            print("[ERROR] --time-range cannot be combined with --keep-videos.", file=sys.stderr)
            return 2
        if str(getattr(args, "stream_mode", "sparse") or "sparse").lower() != "sparse":
            print("[ERROR] --time-range requires --stream-mode sparse.", file=sys.stderr)
            return 2
        try:
            parse_time_range(raw_time_range)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2

    session_nums = parse_session_list(args.sessions) if args.sessions else None
    batch_run_id = str(getattr(args, "run_id", "") or VersionedRunStore.make_run_id())
    stop_file = Path(args.stop_file) if args.stop_file else None
    if stop_file and stop_file.exists():
        stop_file.unlink()

    prof_dir = Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR
    out_root = Path(args.out_root) if args.out_root else SESSIONS_DIR
    play_url_override = ""

    if args.auto_open_course and not args.headless_url and not args.target_id:
        play_url_override = open_hdu_course_play_center(port=args.port, course_keyword=args.course)
        print(f"[INFO] Auto-opened course '{args.course}' play-center URL.", flush=True)

    spawned_headless = False
    url_match = args.url_match
    proc = None

    if (args.handoff_headless or args.headless_url or play_url_override) and not args.target_id:
        override = args.headless_url or play_url_override or None
        if override:
            url_match = ""
        proc, active_url = handoff_to_headless(
            port=args.port,
            url_match=args.url_match,
            browser=args.browser,
            profile_dir=prof_dir,
            window_size=(args.width, args.height),
            url_override=override,
            no_sandbox=args.no_sandbox,
            mute_audio=True,
        )
        spawned_headless = True
        print(
            f"[INFO] Headless muted browser ready (pid={proc.pid}, port={args.port}, url={_sanitize_url_for_log(active_url)})",
            flush=True,
        )

    print(
        f"[INFO] Connecting CDP on port {args.port} (url_match='{url_match}', target_id='{args.target_id}')...",
        flush=True,
    )
    target = find_page_target(
        port=args.port,
        url_match=url_match,
        wait_seconds=15.0,
        target_id=args.target_id,
    )
    cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=12.0)
    is_hdu_target = "course.hdu.edu.cn" in str(target.get("url") or "")

    try:
        cdp.enable_page()
        cdp.install_silent_pause_hook()

        if session_nums is None:
            session_dir = Path(args.session_dir) if args.session_dir else (out_root / args.course / args.session)
            policy = resolve_single_session_policy(
                args.session,
                is_hdu_target=is_hdu_target,
                current_page=bool(getattr(args, "current_page", False)),
                from_start_flag=False,
            )
            if policy["require_select"] and policy["session_num"] is not None:
                print(
                    f"[INFO] Verifying/selecting HDU session S{policy['session_num']:02d} (pass --current-page to skip)...",
                    flush=True,
                )
                sel = cdp.select_hdu_session(int(policy["session_num"]), wait_seconds=35.0)
                print(f"[INFO] Selected session: {_sanitize_select_info(sel)}", flush=True)

            manifest = _fetch_single_session(
                args=args,
                cdp=cdp,
                session_name=args.session,
                session_dir=session_dir,
                run_id=batch_run_id,
            )
            return int(manifest.get("exit_code", 0))

        course_dir = out_root / args.course
        course_dir.mkdir(parents=True, exist_ok=True)
        queue_manifest_path = course_dir / "queue_manifest.json"
        queue_data: dict[str, Any] = {
            "course": args.course,
            "run_id": batch_run_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "requested_sessions": session_nums,
            "parallel_workers": 1,
            "capture_backend": "direct_mp4",
            "speed_hint": 1.0,
            "results": [],
        }
        had_failure = False
        if not spawned_headless:
            cdp.wait_for_videos(timeout=35.0, require_ready=False, wait_hdu_ui=True)
        for s_num in session_nums:
            if stop_file and stop_file.exists():
                print("[INFO] stop_file detected; stopping fetch queue before next session.", flush=True)
                break
            s_name = f"S{s_num:02d}"
            s_dir = course_dir / s_name
            if args.resume and _is_session_completed(s_dir):
                print(f"[RESUME] Skipping already-completed session {s_name}.", flush=True)
                queue_data["results"].append(
                    {
                        "session": s_name,
                        "attempt_status": "skipped_existing",
                        "status": "skipped_existing",
                        "capture_status": "complete",
                    }
                )
                VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
                continue

            print(f"\n[FETCH] Selecting session {s_name}...", flush=True)
            try:
                sel = cdp.select_hdu_session(s_num, wait_seconds=35.0)
                print(f"[FETCH] Selected {s_name}: {_sanitize_select_info(sel)}", flush=True)
            except Exception as exc:
                had_failure = True
                print(f"[ERROR] Failed to select {s_name}: {exc}", flush=True)
                s_dir.mkdir(parents=True, exist_ok=True)
                err_payload = {
                    "run_id": batch_run_id,
                    "session": s_name,
                    "status": "select_failed",
                    "error": str(exc),
                }
                VersionedRunStore.atomic_write_json(s_dir / f"select_error_{batch_run_id}.json", err_payload)
                VersionedRunStore.atomic_write_json(s_dir / "select_error.json", err_payload)
                queue_data["results"].append(
                    {
                        "session": s_name,
                        "attempt_status": "select_failed",
                        "status": "select_failed",
                        "capture_status": "failed",
                        "error": str(exc),
                    }
                )
                VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
                continue

            manifest = _fetch_single_session(
                args=args,
                cdp=cdp,
                session_name=s_name,
                session_dir=s_dir,
                run_id=batch_run_id,
            )
            exit_rc = int(manifest.get("exit_code", 0))
            if exit_rc != 0:
                had_failure = True
            queue_data["results"].append(
                {
                    "session": s_name,
                    "attempt_status": "recorded" if exit_rc == 0 else "failed",
                    "status": "ok" if exit_rc == 0 else "failed",
                    "capture_status": manifest.get("capture_status"),
                    "stop_reason": manifest.get("stop_reason"),
                    "visual_mode": manifest.get("visual_mode"),
                    "effective_speed": 1.0,
                    "lecture_captured_sec": manifest.get("lecture_captured_sec", 0.0),
                    "audio_sec": manifest.get("audio", {}).get("audio_sec", 0.0) if isinstance(manifest.get("audio"), dict) else 0.0,
                    "slides": len(manifest.get("slides", [])) if isinstance(manifest.get("slides"), list) else 0,
                    "blackboard": len(manifest.get("blackboard", [])) if isinstance(manifest.get("blackboard"), list) else 0,
                }
            )
            VersionedRunStore.atomic_write_json(queue_manifest_path, queue_data)
        print(f"\n=== Fetch Queue Manifest saved: {queue_manifest_path} ===", flush=True)
        return 1 if had_failure else 0
    finally:
        cdp.close()
        if spawned_headless and not args.keep_browser:
            print("[INFO] Closing spawned headless browser cleanly...", flush=True)
            close_cdp_browser(port=args.port, profile_dir=prof_dir, wait_seconds=8.0)
            if proc is not None:
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass


def cmd_sheets(args: argparse.Namespace) -> int:
    session_dir = Path(args.session_dir)
    manifest, m_path, _ = load_session_manifest(session_dir)
    clean = bool(getattr(args, "clean", False))
    sheets = _rebuild_sheets(m_path.parent, manifest, clean=clean)
    if not clean:
        manifest["sheets"] = sheets
        VersionedRunStore.atomic_write_json(m_path, manifest)
    print(json.dumps(sheets, ensure_ascii=False, indent=2))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    report = audit_course(
        course_dir=Path(args.course_dir),
        report_dir=Path(args.report_dir),
        deep_audio=bool(args.deep_audio),
    )
    print(
        json.dumps(
            {
                "rule_version": report["rule_version"],
                "status_counts": report["status_counts"],
                "totals": report["totals"],
                "report_dir": str(Path(args.report_dir).resolve()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _build_session_review_html(
    session_dir: Path,
    out_dir: Path,
    *,
    audio_rel: str = "",
    html_name: str = "review.html",
    timeline_name: str = "timeline.json",
) -> dict[str, Any]:
    import os

    s_dir = Path(session_dir).resolve()
    manifest, m_path, _ = load_session_manifest(s_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tl = build_timeline(manifest)
    (out_dir / timeline_name).write_text(json.dumps(tl, ensure_ascii=False, indent=2), encoding="utf-8")

    mp3_path = m_path.parent / "audio.mp3"
    eff_audio_rel = audio_rel or os.path.relpath(mp3_path, out_dir).replace("\\", "/")

    slides_for_html = []
    for sl in manifest.get("slides") or []:
        sp, _ = resolve_session_relpath(m_path.parent, str(sl.get("path") or ""))
        rel_p = os.path.relpath(sp, out_dir).replace("\\", "/") if sp is not None else ""
        slides_for_html.append(
            {
                "index": sl.get("index", 0),
                "t_start": sl.get("t_start", 0.0),
                "t_end": sl.get("t_end", 0.0),
                "rel_path": rel_p,
            }
        )

    bb_for_html = []
    for bb in manifest.get("blackboard") or []:
        bb_rel = str(bb.get("enhanced_path") or bb.get("path") or bb.get("raw_path") or "")
        bp, _ = resolve_session_relpath(m_path.parent, bb_rel)
        rel_p = os.path.relpath(bp, out_dir).replace("\\", "/") if bp is not None else ""
        bb_t0 = float(bb.get("t_start") if bb.get("t_start") is not None else (bb.get("lecture_ts") or 0.0))
        bb_t1 = float(bb.get("t_end") if bb.get("t_end") is not None else bb_t0)
        bb_for_html.append(
            {
                "index": bb.get("index", 0),
                "t_start": bb_t0,
                "t_end": bb_t1,
                "rel_path": rel_p,
            }
        )

    evidence_items: list[dict[str, Any]] = []
    ev_path = out_dir / "evidence.jsonl"
    if ev_path.is_file():
        for line in ev_path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                evidence_items.append(json.loads(line))

    html_path = generate_review_html(
        session_meta={"course": manifest.get("course", ""), "session": manifest.get("session", s_dir.name)},
        timeline=tl,
        out_path=out_dir / html_name,
        audio_rel_path=eff_audio_rel,
        evidence_items=evidence_items,
        slides=slides_for_html,
        blackboard=bb_for_html,
    )
    return {
        "session": s_dir.name,
        "timeline": str(out_dir / timeline_name),
        "review_html": str(html_path),
        "segments": len(tl["segments"]),
        "coverage": tl["coverage"],
        "rollbacks": len(tl["rollbacks"]),
    }


def cmd_timeline(args: argparse.Namespace) -> int:
    if args.course_dir:
        from core.audit import _discover_session_names

        if not args.out_dir:
            print("[ERROR] --out-dir is required when using --course-dir.", file=sys.stderr)
            return 2
        course_dir = Path(args.course_dir).resolve()
        out_dir = Path(args.out_dir).resolve()
        results: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for s_name in _discover_session_names(course_dir):
            s_dir = course_dir / s_name
            try:
                results.append(
                    _build_session_review_html(
                        s_dir,
                        out_dir,
                        audio_rel=args.audio_rel,
                        html_name=f"{s_name}_review.html",
                        timeline_name=f"{s_name}_timeline.json",
                    )
                )
            except Exception as exc:
                skipped.append({"session": s_name, "error": str(exc)})
        print(
            json.dumps(
                {"course": course_dir.name, "out_dir": str(out_dir), "generated": len(results), "skipped": skipped, "sessions": results},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    s_dir = Path(args.session_dir).resolve()
    _, m_path, _ = load_session_manifest(s_dir)
    out_dir = Path(args.out_dir).resolve() if args.out_dir else m_path.parent
    res = _build_session_review_html(s_dir, out_dir, audio_rel=args.audio_rel)
    res.pop("session", None)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    from core.pack import pack_course_for_multimodal

    course_dir = Path(args.course_dir) if args.course_dir else None
    session_dir = Path(args.session_dir) if args.session_dir else None
    if args.course:
        course_dir = SESSIONS_DIR / str(args.course)
        out_dir = Path(args.out_dir) if args.out_dir else (PROJECT_ROOT / "exports" / str(args.course))
    else:
        if not args.out_dir:
            print("[ERROR] --out-dir is required unless --course is specified.", file=sys.stderr)
            return 2
        out_dir = Path(args.out_dir)

    sess_nums = parse_session_list(args.sessions) if args.sessions else None
    fmt = str(args.format)
    clean = bool(args.clean) if args.clean is not None else (fmt in ("pdf", "jpg"))
    summary = pack_course_for_multimodal(
        course_dir=course_dir,
        session_dir=session_dir,
        out_dir=out_dir,
        session_nums=sess_nums,
        batch_size=int(args.batch_size),
        audio_bitrate=str(args.audio_bitrate),
        sheet_format=fmt,
        clean_sheets=clean,
        skip_empty=bool(args.skip_empty),
        compact_sheets=bool(args.compact_sheets),
        force=bool(args.force),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_link_notes(args: argparse.Namespace) -> int:
    from core.notes_linker import link_notes

    if args.course:
        c_dir = Path(args.course_dir) if args.course_dir else (SESSIONS_DIR / str(args.course))
        n_path = Path(args.notes_path) if args.notes_path else (PROJECT_ROOT / "notes")
    else:
        if not args.notes_path or not args.course_dir:
            print("[ERROR] Must supply --course, or both --notes-path and --course-dir.", file=sys.stderr)
            return 2
        c_dir = Path(args.course_dir)
        n_path = Path(args.notes_path)

    res = link_notes(
        notes_path=n_path,
        course_dir=c_dir,
        review_dir=Path(args.review_dir) if args.review_dir else None,
        in_place=bool(args.in_place),
        bundle_assets=bool(getattr(args, "bundle_assets", False)),
        detach_audio=bool(getattr(args, "detach_audio", False)),
    )
    rc = 0
    if bool(getattr(args, "check", False)):
        chk = check_notes(
            target_dir=n_path,
            source_root=c_dir.parent if c_dir.parent.name == "sessions" else c_dir,
            profile="personal",
            selected_files=None if args.in_place else [Path(p) for p in res["outputs"]],
        )
        res["check_notes"] = chk
        rc = 0 if chk["ok"] else 1
        if not res["outputs"]:
            res["error"] = "No matching notes to check."
            rc = 1
        if int(res.get("skipped_missing_targets") or 0) > 0:
            res["missing_targets_error"] = True
            rc = 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return rc


def cmd_clean(args: argparse.Namespace) -> int:
    from core.clean import clean_course

    c_dir = Path(args.course_dir).absolute() if args.course_dir else None
    ws_root = PROJECT_ROOT
    if c_dir is not None:
        ws_root = c_dir.parent.parent if c_dir.parent.name == "sessions" else c_dir.parent
    try:
        res = clean_course(
            course_name=str(args.course or ""),
            course_dir=c_dir,
            stage=str(args.stage),
            workspace_root=ws_root,
            apply=bool(args.apply),
            permanent=bool(args.permanent),
            force=bool(args.force),
            prune_uncited=bool(getattr(args, "prune_uncited", False)),
        )
    except (ValueError, OSError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 2 if res.get("blocked") else 0


def cmd_read_plan(args: argparse.Namespace) -> int:
    plan = build_read_plan(
        session_dir=Path(args.session_dir),
        out_dir=Path(args.out_dir) if args.out_dir else None,
        window_min=float(args.window_min),
        overlap_sec=float(args.overlap_sec),
        deep_audio=bool(args.deep_audio),
    )
    print(
        json.dumps(
            {
                "session": plan["session"],
                "capture_id": plan["capture_id"],
                "source_fingerprint": plan["source_fingerprint"],
                "windows": len(plan["windows"]),
                "active_end_s": plan["active_end_s"],
                "tail_skipped_s": plan["tail_skipped_s"],
                "representative_slides": {
                    "total": plan["representative_slides"]["total"],
                    "kept": plan["representative_slides"]["kept"],
                    "cited_retained": plan["representative_slides"]["cited_retained"],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_check_notes(args: argparse.Namespace) -> int:
    res = check_notes(
        target_dir=Path(args.target_dir),
        source_root=Path(args.source_root) if args.source_root else None,
        profile=str(args.profile),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


def cmd_status(args: argparse.Namespace) -> int:
    from audio.loopback_recorder import list_virtual_sinks
    from browser.cdp_bridge import list_cdp_targets

    print("=== Virtual Audio Sinks ===")
    sinks = list_virtual_sinks()
    for s in sinks:
        print(
            f"  [{s.sink_label}] render={s.render_index} lb={s.loopback_index} "
            f"active={s.active} muted={s.muted} idle={s.idle} peak={s.peak:.4f}"
        )
    if not sinks:
        print("  (none found)")

    print(f"\n=== CDP Browser (port {args.port}) ===")
    try:
        targets = list_cdp_targets(port=args.port, timeout=1.5)
        for t in targets:
            if t.get("type") == "page":
                print(f"  page: {t.get('title')} ({t.get('url', '')[:80]})")
    except Exception:
        print("  (not running or unreachable)")

    print("\n=== Recent Sessions ===")
    if SESSIONS_DIR.exists():
        manifests = sorted(
            SESSIONS_DIR.rglob("manifest.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:10]
        for m in manifests:
            try:
                data = json.loads(m.read_text(encoding="utf-8-sig"))
                print(
                    f"  {m.parent}: status={data.get('capture_status', 'legacy')} "
                    f"visual={data.get('visual_mode')} slides={len(data.get('slides', []))} "
                    f"bb={len(data.get('blackboard', []))} audio={data.get('audio', {}).get('audio_sec', 0):.1f}s"
                )
            except Exception:
                print(f"  {m.parent}: (unreadable manifest)")
    else:
        print("  (none yet)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HDU Smart Classroom background capture & review CLI.")
    p.add_argument("--version", action="version", version=f"hdu-capture {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    pl = sub.add_parser("launch", help="Launch isolated Chromium for HDU Smart Classroom.")
    pl.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    pl.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    pl.add_argument("--url", default="https://course.hdu.edu.cn/")
    pl.add_argument("--profile-dir", default="")
    pl.add_argument("--width", type=int, default=1920)
    pl.add_argument("--height", type=int, default=1080)
    pl.add_argument("--sink", default="", help="Preferred virtual sink keyword")
    pl.add_argument("--extra-origin", action="append", default=[])
    pl.add_argument("--headless", action="store_true", help="Launch invisible headless Chromium (after 1-time QR login)")
    pl.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium")
    pl.add_argument("--wait", action="store_true", help="Keep launcher alive until browser exits")
    pl.set_defaults(func=cmd_launch)

    ph = sub.add_parser("handoff", help="Hand off active headed HDU tab to invisible headless Chromium.")
    ph.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    ph.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    ph.add_argument("--url-match", default="course.hdu.edu.cn")
    ph.add_argument("--url", default="", help="Optional explicit URL override")
    ph.add_argument("--profile-dir", default="")
    ph.add_argument("--width", type=int, default=1920)
    ph.add_argument("--height", type=int, default=1080)
    ph.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium")
    ph.add_argument("--wait", action="store_true", help="Keep launcher alive until headless browser exits")
    ph.set_defaults(func=cmd_handoff)

    pi = sub.add_parser("ingest", help="Process authorized local PPT/teacher MP4 files natively (no browser needed).")
    pi.add_argument("--course", required=True)
    pi.add_argument("--session", required=True, help="Session ID (e.g. S01)")
    pi.add_argument("--ppt-video", default="", help="Path to native PPT MP4 stream")
    pi.add_argument("--teacher-video", default="", help="Path to teacher/chalkboard MP4 stream")
    pi.add_argument("--video", action="append", default=[], help="Auto-classified MP4 path (specify 1 or 2 times)")
    pi.add_argument("--out-root", default="", help="Optional root output directory (defaults to ./sessions)")
    pi.add_argument("--session-dir", default="")
    pi.add_argument("--fps", type=float, default=0.5, help="PPT sampling FPS for Dual-Gate dedup")
    pi.add_argument("--bb-fps", type=float, default=0.25, help="Teacher/blackboard sampling FPS")
    pi.add_argument("--audio-source", choices=["auto", "teacher", "ppt"], default="auto")
    pi.add_argument("--audio-bitrate", default=DEFAULT_AUDIO_BITRATE, help="Mono MP3 output bitrate (default: %(default)s)")
    pi.add_argument("--trim-ppt-margins", action="store_true", help="Trim top toolbar & bottom clock margins from PPT stream")
    pi.add_argument("--no-blackboard", action="store_true")
    pi.add_argument("--sheets", action=argparse.BooleanOptionalAction, default=True, help="Build loose PNG contact sheets during ingest (default: on)")
    pi.add_argument("--max-lecture-minutes", type=float, default=0.0, help="Process only first N minutes (0 = full video)")
    pi.add_argument("--delete-source-videos", action="store_true", help="Delete input MP4 file(s) after verified completion")
    pi.add_argument("--legacy-flat", action="store_true", help="Write directly into session root instead of runs/<run_id>/")
    pi.add_argument("--run-id", default="", help="Optional explicit run identifier")
    pi.set_defaults(func=cmd_ingest)

    pf = sub.add_parser("fetch", help="Read lecture MP4 byte ranges or fetch full streams from the logged-in player.")
    pf.add_argument("--course", required=True)
    pf.add_argument("--session", default="", help="Single session ID (e.g. S01)")
    pf.add_argument("--sessions", default="", help="Batch session queue (e.g. '1-28' or '1,3,5')")
    pf.add_argument("--current-page", action="store_true", help="Fetch whatever session is currently open under --session label")
    pf.add_argument("--resume", action="store_true", help="Skip sessions with a verified complete recording")
    pf.add_argument("--auto-open-course", action="store_true", help="Auto-click matching --course card on #/home before handoff")
    pf.add_argument("--out-root", default="", help="Optional root output directory (defaults to ./sessions)")
    pf.add_argument("--session-dir", default="")
    pf.add_argument("--target-id", default="", help="Internal: attach directly to a specific CDP targetId")
    pf.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    pf.add_argument("--profile-dir", default="")
    pf.add_argument("--width", type=int, default=1920)
    pf.add_argument("--height", type=int, default=1080)
    pf.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    pf.add_argument("--url-match", default="course.hdu.edu.cn")
    pf.add_argument("--channel", default="教师1")
    pf.add_argument("--layout", default="双屏")
    pf.add_argument("--fps", type=float, default=0.5)
    pf.add_argument("--bb-fps", type=float, default=0.25)
    pf.add_argument("--audio-source", choices=["auto", "teacher", "ppt"], default="auto")
    pf.add_argument("--audio-bitrate", default=DEFAULT_AUDIO_BITRATE, help="Mono MP3 output bitrate (default: %(default)s)")
    pf.add_argument("--trim-ppt-margins", action="store_true")
    pf.add_argument("--no-blackboard", action="store_true")
    pf.add_argument("--sheets", action=argparse.BooleanOptionalAction, default=False, help="Build loose PNG contact sheets during fetch (default: off; pack builds PDFs on demand)")
    pf.add_argument("--max-lecture-minutes", type=float, default=0.0)
    pf.add_argument("--download-timeout", type=float, default=60.0)
    pf.add_argument("--download-workers", type=int, default=2, help="Parallel HTTP download workers (default 2)")
    pf.add_argument(
        "--stream-mode",
        choices=["sparse", "smart", "both", "ppt-only"],
        default="sparse",
        help=(
            "sparse samples keyframes and extracts audio (default). "
            "smart checks the classified PPT stream for audio and may fetch both. "
            "both downloads all selected streams. "
            "ppt-only selects the classified PPT stream when both sizes are known."
        ),
    )
    pf.add_argument("--ppt-interval", type=float, default=6.0, help="Sparse mode PPT keyframe interval in seconds (default 6.0)")
    pf.add_argument("--max-bb-frames", type=int, default=75, help="Sparse/smart mode max remote blackboard keyframes (default 75)")
    pf.add_argument("--time-range", default="", help="Sparse rescue clip range MM:SS-MM:SS (never updates current.json)")
    pf.add_argument("--no-audio", action="store_true", help="Skip audio extraction (requires --time-range)")
    pf.add_argument("--no-empty-room-skip", action="store_true", help="Disable strict 3-way AND empty-room preflight skip")
    pf.add_argument("--no-full-fallback", action="store_true", help="Fail closed instead of falling back to full MP4 download")
    pf.add_argument("--keep-videos", action="store_true", help="Fetch complete MP4 streams and retain them after successful ingestion")
    pf.add_argument("--legacy-flat", action="store_true", help="Write directly into session root instead of runs/<run_id>/")
    pf.add_argument("--run-id", default="")
    pf.add_argument("--handoff-headless", action="store_true", help="Close headed Chrome & relaunch active tab headless muted")
    pf.add_argument("--headless-url", default="", help="Launch headless muted Chrome directly to this URL")
    pf.add_argument("--keep-browser", action="store_true", help="Keep spawned headless browser alive after fetching")
    pf.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium")
    pf.add_argument("--auto-config", action=argparse.BooleanOptionalAction, default=True)
    pf.add_argument("--stop-file", default="")
    pf.set_defaults(func=cmd_fetch)

    pr = sub.add_parser("record", help="Fallback: record silent virtual-sink audio + background PPT/BB.")
    pr.add_argument("--course", required=True)
    pr.add_argument("--session", default="", help="Single session ID (e.g. S39)")
    pr.add_argument("--sessions", default="", help="Batch session queue (e.g. '37,38,39' or '37-39')")
    pr.add_argument("--current-page", action="store_true", help="Explicitly record whatever page is currently open under --session label")
    pr.add_argument("--strict-sink", action="store_true", help="Fail closed if assigned virtual sink is missing, busy, or mismatched")
    pr.add_argument("--legacy-flat", action="store_true", help="Write directly into session root instead of runs/<run_id>/")
    pr.add_argument("--run-id", default="", help="Internal: explicit run identifier for versioned storage")
    pr.add_argument("--child-worker", action="store_true", help="Internal: child worker inside parallel queue")
    pr.add_argument("--parallel", type=int, default=1, help="Concurrent virtual-sink workers for --sessions (1..8, clamped to idle sinks)")
    pr.add_argument("--resume", action="store_true", help="Skip sessions with a verified complete recording")
    pr.add_argument("--auto-open-course", action="store_true", help="Auto-click matching --course card on #/home before handoff")
    pr.add_argument("--out-root", default="", help="Optional root output directory (defaults to ./sessions)")
    pr.add_argument("--session-dir", default="")
    pr.add_argument("--target-id", default="", help="Internal: attach directly to a specific CDP targetId")
    pr.add_argument("--no-queue-manifest", action="store_true", help="Internal: skip writing queue_manifest.json in child worker")
    pr.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    pr.add_argument("--profile-dir", default="")
    pr.add_argument("--width", type=int, default=1920)
    pr.add_argument("--height", type=int, default=1080)
    pr.add_argument("--extra-origin", action="append", default=[])
    pr.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    pr.add_argument("--url-match", default="course.hdu.edu.cn")
    pr.add_argument("--title-match", default="")
    pr.add_argument("--browser-pid", type=int, default=None)
    pr.add_argument("--sink", default="")
    pr.add_argument("--speed", type=float, default=2.0)
    pr.add_argument("--channel", default="教师1")
    pr.add_argument("--layout", default="双屏")
    pr.add_argument("--max-minutes", type=float, default=30.0)
    pr.add_argument("--max-lecture-minutes", type=float, default=0.0, help="Stop once N minutes of lecture video time elapsed (0 = disabled)")
    pr.add_argument("--fps", type=float, default=0.5)
    pr.add_argument("--silence-guard", type=float, default=5.0)
    pr.add_argument("--no-blackboard", action="store_true")
    pr.add_argument("--sheets", action=argparse.BooleanOptionalAction, default=True, help="Build loose PNG contact sheets during record (default: on)")
    pr.add_argument("--capture-backend", choices=["auto", "printwindow", "cdp"], default="auto")
    pr.add_argument("--handoff-headless", action="store_true", help="Close headed Chrome & relaunch active tab headless")
    pr.add_argument("--headless-url", default="", help="Launch headless Chrome directly to this URL")
    pr.add_argument("--keep-browser", action="store_true", help="Keep spawned headless browser alive after recording")
    pr.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium")
    pr.add_argument("--auto-config", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--auto-play", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--auto-pause", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--from-start", action=argparse.BooleanOptionalAction, default=None)
    pr.add_argument("--stop-file", default="")
    pr.set_defaults(func=cmd_record)

    ps = sub.add_parser("sheets", help="Rebuild contact sheets for a session folder.")
    ps.add_argument("--session-dir", required=True)
    ps.add_argument("--clean", action="store_true", help="Write filtered sheets to sheets_clean/ without replacing originals")
    ps.set_defaults(func=cmd_sheets)

    pa = sub.add_parser("audit", help="Read-only offline health audit of a course directory.")
    pa.add_argument("--course-dir", required=True)
    pa.add_argument("--report-dir", required=True)
    pa.add_argument("--deep-audio", action="store_true", help="Run FFmpeg full decode & silencedetect")
    pa.set_defaults(func=cmd_audit)

    ptl = sub.add_parser("timeline", help="Build segmented timeline.json & offline review.html.")
    tl_src = ptl.add_mutually_exclusive_group(required=True)
    tl_src.add_argument("--session-dir")
    tl_src.add_argument("--course-dir")
    ptl.add_argument("--out-dir", default="", help="Write timeline/review.html to this separate directory")
    ptl.add_argument("--audio-rel", default="", help="Optional override relative path to audio.mp3")
    ptl.set_defaults(func=cmd_timeline)

    prp = sub.add_parser("read-plan", help="Generate audio reading window plan & representative slide list.")
    prp.add_argument("--session-dir", required=True)
    prp.add_argument("--out-dir", default="")
    prp.add_argument("--window-min", type=float, default=10.0)
    prp.add_argument("--overlap-sec", type=float, default=15.0)
    prp.add_argument("--deep-audio", action="store_true")
    prp.set_defaults(func=cmd_read_plan)

    pcn = sub.add_parser("check-notes", help="Validate notes, evidence.jsonl, read plans, links & claims.")
    pcn.add_argument("--target-dir", required=True)
    pcn.add_argument("--source-root", default="")
    pcn.add_argument("--profile", choices=["strict", "personal"], default="strict")
    pcn.set_defaults(func=cmd_check_notes)

    ppk = sub.add_parser("pack", help="Pack clean <=9.8MB audio + PDF/JPG/PNG/overview sheets for Gemini/NotebookLM.")
    pk_src = ppk.add_mutually_exclusive_group(required=True)
    pk_src.add_argument("--course", help="Course name under ./sessions/<course> (outputs to ./exports/<course> by default)")
    pk_src.add_argument("--course-dir")
    pk_src.add_argument("--session-dir")
    ppk.add_argument("--out-dir", default="", help="Output directory (optional when --course is set)")
    ppk.add_argument("--format", choices=["pdf", "jpg", "png", "overview"], default="pdf", help="Output sheet format (default: pdf)")
    ppk.add_argument("--clean", action=argparse.BooleanOptionalAction, default=None, help="Purify slides for sheets (default on for pdf/jpg)")
    ppk.add_argument("--skip-empty", action=argparse.BooleanOptionalAction, default=True, help="Skip empty-room / silent blank sessions (default: on)")
    ppk.add_argument("--sessions", default="", help="Optional session range (e.g. '1-4' or '1,3,5')")
    ppk.add_argument("--batch-size", type=int, default=4, help="Sessions per batch folder (0 = flat output dir)")
    ppk.add_argument("--audio-bitrate", default="24k")
    ppk.add_argument("--compact-sheets", action="store_true", help="Rebuild representative-only contact sheets")
    ppk.add_argument("--force", action="store_true", help="Re-encode or copy audio even when the cached export is verified")
    ppk.set_defaults(func=cmd_pack)

    pln = sub.add_parser("link-notes", help="Link/bundle cited HD slides, boards & cited-only review.html#t= into notes/.")
    pln.add_argument("--course", default="", help="Course name under ./sessions/<course> (defaults notes path to ./notes)")
    pln.add_argument("--notes-path", default="", help="Markdown file or notes directory")
    pln.add_argument("--course-dir", default="")
    pln.add_argument("--review-dir", default="", help="Optional directory for generated review.html files")
    pln.add_argument("--in-place", action="store_true", help="Edit Markdown files in place instead of writing *_linked.md")
    pln.add_argument("--bundle-assets", action="store_true", help="Copy cited HD slides/boards into notes/_assets/<course>/ and rewrite links")
    pln.add_argument("--detach-audio", action="store_true", help="Detach _review/ audio links cleanly for post-exam offline archiving")
    pln.add_argument("--check", action="store_true", help="Run check-notes --profile personal after linking")
    pln.set_defaults(func=cmd_link_notes)

    pcl = sub.add_parser("clean", help="Pure-stdlib lifecycle cleanup (dry-run & Windows Recycle Bin by default).")
    cl_src = pcl.add_mutually_exclusive_group(required=True)
    cl_src.add_argument("--course", help="Course name under ./sessions/<course>")
    cl_src.add_argument("--course-dir", help="Explicit path to course directory")
    pcl.add_argument("--stage", choices=["staging", "slim", "archive"], default="slim", help="Cleanup stage (default: slim)")
    pcl.add_argument("--apply", action="store_true", help="Execute cleanup (without --apply, only prints dry-run preview)")
    pcl.add_argument("--prune-uncited", action="store_true", help="Also recycle uncited non-annotated slides during slim (keeps cited, annotated & enhanced boards)")
    pcl.add_argument("--permanent", action="store_true", help="Permanently delete instead of moving to Windows Recycle Bin")
    pcl.add_argument("--force", action="store_true", help="Bypass non-hard safety gates (never bypasses hard denylist or in-course .md archive guard)")
    pcl.set_defaults(func=cmd_clean)

    pt = sub.add_parser("status", help="Show virtual sinks, CDP status, and recent sessions.")
    pt.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    pt.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
