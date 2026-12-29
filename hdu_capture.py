"""Unified CLI for HDU Smart Classroom background lecture capture.

Subcommands:
  launch   Open isolated 1920x1080 Chrome/Edge with occlusion-disable flags & CDP port.
  handoff  Close headed Chrome gracefully & relaunch its play-center URL in headless mode.
  record   Silently capture virtual-sink audio (MP3) + PPT/blackboard PNGs (single or queue).
  sheets   Rebuild 3x2 contact sheets from an existing session folder.
  status   Inspect virtual audio sinks, running CDP browser telemetry, and recent sessions.

Strict compliance:
- Zero network/stream sniffing, zero .mp4 downloading, zero Windows OS audio setting changes.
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

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from audio.loopback_recorder import (
    VirtualLoopbackRecorder,
    list_virtual_sinks,
    pick_idle_virtual_sink,
)
from browser.cdp_bridge import (
    CDPClient,
    DEFAULT_CDP_PORT,
    DEFAULT_PROFILE_DIR,
    close_browser_target,
    close_cdp_browser,
    create_browser_window_target,
    find_page_target,
    handoff_to_headless,
    launch_hdu_browser,
    list_cdp_targets,
    open_hdu_course_play_center,
)
from vision.blackboard import BlackboardTracker
from vision.contact_sheet import build_contact_sheets, format_mmss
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

SESSIONS_DIR = PROJECT_ROOT / "sessions"
__version__ = "2.3.4"


def _is_session_completed(session_dir: Path) -> bool:
    """Return True if a session folder holds a cleanly completed recording manifest."""
    m_path = session_dir / "manifest.json"
    if not m_path.is_file():
        return False
    try:
        m = json.loads(m_path.read_text(encoding="utf-8"))
        audio = m.get("audio") or {}
        return (
            m.get("stop_reason") == "video_ended"
            and audio.get("silence_alert") is False
            and int(audio.get("file_bytes", 0) or 0) > 10_000
        )
    except Exception:
        return False


def _build_target_keywords(primary_sink) -> list[str]:
    kws = [primary_sink.keyword]
    for s in list_virtual_sinks():
        if s.keyword not in kws:
            kws.append(s.keyword)
    for fallback in ("Steam Streaming Speakers", "网易虚拟音频设备"):
        if fallback not in kws:
            kws.append(fallback)
    return kws


def _pick_primary_video(videos: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not videos:
        return None
    playing = [v for v in videos if not v.get("paused", True) and v.get("duration", 0) > 0]
    if playing:
        return max(playing, key=lambda v: v.get("duration", 0))
    return max(videos, key=lambda v: v.get("duration", 0))


def _rebuild_sheets(session_dir: Path, manifest: dict[str, Any]) -> dict[str, list[str]]:
    sheets_dir = session_dir / "sheets"
    slides = manifest.get("slides", [])
    ppt_items = []
    for s in slides:
        tag = "红笔" if s.get("has_annotations") else "PPT"
        lbl = f"#{s['index']:02d} | {format_mmss(s['t_start'])}-{format_mmss(s['t_end'])} | {tag}"
        ppt_items.append({"path": s["path"], "label": lbl})
    ppt_sheets = build_contact_sheets(
        ppt_items, sheets_dir, prefix="ppt_sheet", cols=3, rows=2, min_tile_w=400, max_tile_w=540
    )

    bbs = manifest.get("blackboard", [])
    bb_items = []
    for b in bbs:
        lbl = f"BB#{b['index']:02d} | {format_mmss(b['lecture_ts'])} | 黑板增强"
        bb_items.append({"path": b["enhanced_path"], "label": lbl})
    bb_sheets = build_contact_sheets(
        bb_items, sheets_dir, prefix="bb_sheet", cols=2, rows=2, min_tile_w=460, max_tile_w=640
    )

    return {"ppt_sheets": ppt_sheets, "bb_sheets": bb_sheets}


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
    sink = pick_idle_virtual_sink(preferred_keyword=args.sink or None)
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
    print(f"Target silent virtual sink: {sink.sink_label} (idle={sink.idle}, peak={sink.peak:.4f})", flush=True)
    print("\n下一步操作指引：", flush=True)
    if args.headless:
        print("  1. 无窗口隐形模式已启动，record 将自动使用 CDP 截屏（无最小化问题）。", flush=True)
        print("  2. 若尚未登录，请先不带 --headless 启动完成一次手机钉钉扫码。", flush=True)
    else:
        print("  1. 首次使用请在弹出的专用浏览器中用手机钉钉扫码登录杭电智慧课堂。", flush=True)
        print("  2. 打开要复习的课程节次：声道选「教师1」，画面布局选「双屏」（PPT 与教室黑板并排）。", flush=True)
        print("  3. 倍速默认选「2.0x」（快语速/重口音/混响大的老师改选「1.5x」，勿用 1.6x）。", flush=True)
        print("  4. 保持该窗口放在其他软件后面即可——请勿点右上角最小化「—」（或下次登录过后改用 --headless 全隐形后台跑）。", flush=True)
    print("  5. 准备好后运行 record 子命令（默认 --capture-backend auto）开始静默后台录制。", flush=True)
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
    cdp: CDPClient,
    target: dict[str, Any],
    session_name: str,
    session_dir: Path,
    sink,
    target_kws: list[str],
    active_backend: str,
    from_start: bool,
    stop_file: Path | None,
    hwnd: int | None,
) -> dict[str, Any]:
    """Capture one lecture session using an already-connected CDP client."""
    slides_dir = session_dir / "slides"
    bb_dir = session_dir / "blackboard"
    sheets_dir = session_dir / "sheets"
    for d in (slides_dir, bb_dir, sheets_dir):
        d.mkdir(parents=True, exist_ok=True)
    audio_path = session_dir / "audio.mp3"
    manifest_path = session_dir / "manifest.json"

    recorder = VirtualLoopbackRecorder(
        out_mp3_path=audio_path,
        sink=sink,
        silence_guard_seconds=args.silence_guard,
    )
    dedup = SlideDeduplicator(out_dir=slides_dir, ink_debounce_frames=2)
    bb_tracker = None if args.no_blackboard else BlackboardTracker(out_dir=bb_dir)
    health = WindowHealthMonitor(frozen_seconds=15.0, min_bad_frames=3)

    sync_points: list[dict[str, Any]] = []
    start_wall = time.monotonic()
    last_cap_wall = 0.0
    last_sync_wall = 0.0
    last_report_wall = start_wall
    cap_interval = 1.0 / max(0.1, float(args.fps))
    max_sec = float(args.max_minutes) * 60.0
    max_lecture_sec = float(getattr(args, "max_lecture_minutes", 0.0) or 0.0) * 60.0
    start_video_ts: float | None = None
    prev_video_ts: float | None = None
    last_video_ts: float = 0.0
    lecture_captured_sec: float = 0.0
    near_end_since: float | None = None
    last_progress_wall: float = start_wall
    stall_nudge_count: int = 0
    last_nudge_wall: float = 0.0
    step_delta: float = 0.0
    cloud_resume_reseek_done = False
    is_hdu_target = "course.hdu.edu.cn" in str(target.get("url") or "")
    stop_reason = "completed"
    captured_frames = 0
    last_sink_state: dict[str, Any] = {}
    last_tel: dict[str, Any] = {}
    player_config: dict[str, Any] = {}

    try:
        # Ensure `<video>` metadata and HDU player controls are mounted before starting audio/capture
        req_videos = 2 if args.layout == "双屏" else 1
        cdp.wait_for_videos(timeout=45.0, require_ready=True, wait_hdu_ui=True, min_videos=req_videos)
        last_sink_state = cdp.install_audio_sink_hook(target_kws)
        print(
            f"[INFO] [{session_name}] Audio sink hook: target={last_sink_state.get('targetLabel')} "
            f"bound={last_sink_state.get('boundCount')} err={last_sink_state.get('lastError')}",
            flush=True,
        )
        if last_sink_state.get("lastError"):
            print(
                f"[WARN] setSinkId reported '{last_sink_state.get('lastError')}'. "
                "Verify media_stream_mic pre-seed or opt-in Volume Mixer fallback.",
                flush=True,
            )

        if args.auto_config:
            player_config = cdp.configure_hdu_player(
                speed=args.speed,
                channel=args.channel,
                layout=args.layout,
                from_start=from_start,
            )
            print(f"[INFO] [{session_name}] Player config: {player_config}", flush=True)

        config_applied = bool(
            (not args.auto_config)
            or (
                player_config.get("hduUiDetected")
                if is_hdu_target
                else (
                    player_config.get("hduUiDetected")
                    or any(abs(float(r) - float(args.speed)) <= 0.05 for r in (player_config.get("videoRates") or []))
                )
            )
        )
        config_retries = 0
        last_retry_wall = time.monotonic()

        print(
            f"[INFO] [{session_name}] HWND={hwnd}, capture_backend={active_backend}, "
            f"fps={args.fps}, max={args.max_minutes}m, max_lecture={getattr(args, 'max_lecture_minutes', 0.0)}m, "
            f"from_start={from_start}",
            flush=True,
        )

        recorder.start()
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

            try:
                tel = cdp.get_player_telemetry()
                last_tel = tel
                last_sink_state = tel.get("sinkState") or last_sink_state
            except Exception as exc:
                tel = last_tel
                print(f"[WARN] CDP telemetry hiccup: {exc}", flush=True)

            primary = _pick_primary_video(tel.get("videos", [])) if tel else None
            paused = bool(primary.get("paused", True)) if primary else False
            ended = bool(primary.get("ended", False)) if primary else False
            video_ts = float(primary.get("currentTime", 0.0)) if primary else wall_elapsed * float(args.speed)
            playback_rate = float(primary.get("playbackRate", args.speed)) if primary else float(args.speed)
            duration = float(primary.get("duration", 0.0)) if primary else 0.0
            video_ready = bool(primary and duration > 0 and int(primary.get("readyState", 0) or 0) >= 2)

            if video_ready:
                if (
                    from_start
                    and not cloud_resume_reseek_done
                    and wall_elapsed <= 25.0
                    and (
                        (prev_video_ts is not None and (video_ts - prev_video_ts) > 25.0)
                        or (prev_video_ts is None and video_ts > 20.0)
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
                    start_video_ts = 0.0
                    prev_video_ts = 0.0
                    last_video_ts = 0.0
                    lecture_captured_sec = 0.0
                    time.sleep(0.4)
                    continue
                if start_video_ts is None:
                    start_video_ts = video_ts
                step_delta = abs(video_ts - prev_video_ts) if prev_video_ts is not None else 0.0
                if prev_video_ts is None or step_delta >= 0.15:
                    last_progress_wall = now
                    stall_nudge_count = 0
                if prev_video_ts is not None:
                    delta = video_ts - prev_video_ts
                    if 0.0 <= delta <= 25.0:
                        lecture_captured_sec += delta
                prev_video_ts = video_ts
                last_video_ts = video_ts

                # Near-end auto-stop (HDU players sometimes pause ~2s before duration without firing ended)
                if duration >= 60.0 and video_ts >= (duration - 6.0) and (paused or step_delta < 0.05):
                    if near_end_since is None:
                        near_end_since = now
                    elif (now - near_end_since) >= 4.0:
                        print(
                            f"[INFO] [{session_name}] Reached end of video ({video_ts:.1f}/{duration:.1f}s); stopping cleanly.",
                            flush=True,
                        )
                        stop_reason = "video_ended"
                        break
                else:
                    near_end_since = None

                # Stall auto-nudge + fast-fail instead of hanging until max_minutes
                if not paused and not ended and (duration <= 0 or video_ts < (duration - 6.0)):
                    stalled_sec = now - last_progress_wall
                    if stalled_sec >= 20.0 and stall_nudge_count < 2 and (now - last_nudge_wall) >= 20.0:
                        stall_nudge_count += 1
                        last_nudge_wall = now
                        print(
                            f"[WARN] [{session_name}] Playback stalled at {video_ts:.1f}s for {stalled_sec:.0f}s; "
                            f"nudging playback (#{stall_nudge_count})...",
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
                    if stalled_sec >= 75.0:
                        print(
                            f"[ERROR] [{session_name}] Playback remained stalled at {video_ts:.1f}s for >=75s; aborting cleanly.",
                            flush=True,
                        )
                        stop_reason = "stalled_buffering"
                        break

            # Self-healing retry if initial cold-start config ran before HDU controls appeared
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
                last_sink_state = cdp.install_audio_sink_hook(target_kws)
                player_config = cdp.configure_hdu_player(
                    speed=args.speed,
                    channel=args.channel,
                    layout=args.layout,
                    from_start=False,
                )
                config_applied = bool(
                    player_config.get("hduUiDetected")
                    if is_hdu_target
                    else (
                        player_config.get("hduUiDetected")
                        or any(abs(float(r) - float(args.speed)) <= 0.05 for r in (player_config.get("videoRates") or []))
                    )
                )
                print(f"[INFO] [{session_name}] Retry #{config_retries} player config: {player_config}", flush=True)

            recorder.set_playback_active(bool(primary) and (not paused) and (not ended))

            if (now - last_sync_wall) >= 2.0:
                audio_stats = recorder.get_live_stats()
                sync_points.append(
                    {
                        "wall_sec": round(wall_elapsed, 2),
                        "audio_sec": audio_stats["audio_sec"],
                        "video_currentTime": round(video_ts, 2),
                        "duration": round(duration, 2),
                        "playbackRate": round(playback_rate, 2),
                        "paused": paused,
                        "ended": ended,
                    }
                )
                last_sync_wall = now

            if max_lecture_sec > 0 and lecture_captured_sec >= max_lecture_sec:
                stop_reason = "max_lecture_minutes_reached"
                break

            if ended and wall_elapsed >= 1.5:
                stop_reason = "video_ended"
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
    finally:
        if args.auto_pause:
            try:
                cdp.set_playback_state(False)
            except Exception:
                pass
        audio_stats = recorder.stop()
        slide_records = dedup.finalize()
        bb_records = bb_tracker.finalize() if bb_tracker is not None else []

    effective_speed = _compute_effective_speed(sync_points, fallback_speed=float(args.speed))
    lecture_captured_sec_rounded = round(lecture_captured_sec, 2)
    manifest: dict[str, Any] = {
        "course": args.course,
        "session": session_name,
        "session_dir": str(session_dir),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stop_reason": stop_reason,
        "speed_hint": float(args.speed),
        "effective_speed": round(effective_speed, 3),
        "lecture_captured_sec": lecture_captured_sec_rounded,
        "player_config": player_config,
        "capture_backend": active_backend,
        "visual_mode": health.visual_mode,
        "fallback_reason": health.fallback_reason,
        "captured_frames": captured_frames,
        "audio": audio_stats,
        "sink_state": last_sink_state,
        "slides": [s.to_dict() for s in slide_records],
        "blackboard": [b.to_dict() for b in bb_records],
        "sync_points": sync_points,
    }
    sheets = _rebuild_sheets(session_dir, manifest)
    manifest["sheets"] = sheets
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    size_mb = audio_stats.get("file_bytes", 0) / (1024.0 * 1024.0)
    print(f"\n=== Session Summary ({session_name}) ===")
    print(f"  Session dir  : {session_dir}")
    print(f"  Stop reason  : {stop_reason}")
    print(f"  Speed        : hint={float(args.speed):.2g}x, effective={effective_speed:.2f}x")
    print(f"  Visual mode  : {health.visual_mode} (reason={health.fallback_reason})")
    print(
        f"  Audio MP3    : {audio_path} ({size_mb:.2f} MB, {audio_stats.get('audio_sec', 0):.1f}s, "
        f"max_rms={audio_stats.get('max_rms', 0):.0f})"
    )
    print(f"  Slides saved : {len(slide_records)} -> {len(sheets['ppt_sheets'])} PPT sheet(s)")
    print(f"  Blackboard   : {len(bb_records)} -> {len(sheets['bb_sheets'])} BB sheet(s)")
    if audio_stats.get("silence_alert"):
        print("  [WARN] Silence alert was triggered! Check setSinkId / 教师1 audio channel.")
    return manifest


def cmd_handoff(args: argparse.Namespace) -> int:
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
    print(f"Active URL: {active_url}", flush=True)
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
) -> int:
    """Split --sessions across N headless windows + N isolated virtual-sink subprocesses."""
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

    available_sinks = [s for s in list_virtual_sinks() if s.active and not s.muted]
    req_parallel = max(1, min(8, int(args.parallel)))
    n_workers = min(req_parallel, len(available_sinks), len(pending_sessions))
    if n_workers < 2:
        print(
            f"[WARN] Requested --parallel {req_parallel}, but usable_sinks={len(available_sinks)} "
            f"and pending_sessions={len(pending_sessions)}; falling back to --parallel 1.",
            flush=True,
        )
        return -1

    selected_sinks = available_sinks[:n_workers]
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
            proc, active_url = handoff_to_headless(
                port=args.port,
                url_match=args.url_match,
                browser=args.browser,
                profile_dir=prof_dir,
                window_size=(args.width, args.height),
                url_override=override,
                extra_origins=extra_origins,
                no_sandbox=args.no_sandbox,
            )
            spawned_headless = True
            print(
                f"[INFO] [PARALLEL-{n_workers}] Headless browser ready (pid={proc.pid}, port={args.port}, url={active_url[:90]})",
                flush=True,
            )
        else:
            active_url = str(find_page_target(port=args.port, url_match=url_match, wait_seconds=12.0).get("url") or "")

        tgt1 = find_page_target(port=args.port, url_match=url_match, wait_seconds=15.0)
        play_url = str(tgt1.get("url") or active_url)
        worker_targets: list[dict[str, Any]] = [tgt1]

        # Install early silent sink hook on window 0 before opening additional windows
        c1 = CDPClient(tgt1["webSocketDebuggerUrl"], timeout=12.0)
        try:
            c1.enable_page()
            c1.install_audio_sink_hook([selected_sinks[0].keyword])
        finally:
            c1.close()

        for i in range(1, n_workers):
            tgt_i = create_browser_window_target(
                args.port, play_url, width=args.width, height=args.height, wait_seconds=15.0
            )
            extra_targets.append(tgt_i)
            worker_targets.append(tgt_i)
            ci = CDPClient(tgt_i["webSocketDebuggerUrl"], timeout=12.0)
            try:
                ci.enable_page()
                ci.install_audio_sink_hook([selected_sinks[i].keyword])
            finally:
                ci.close()

        buckets = [pending_sessions[i::n_workers] for i in range(n_workers)]
        summary_parts = [
            f"W{i + 1} ({selected_sinks[i].sink_label}): {buckets[i]}" for i in range(n_workers)
        ]
        print(f"[INFO] [PARALLEL-{n_workers}] " + " | ".join(summary_parts), flush=True)

        def build_child_cmd(target_id: str, sink_kw: str, bucket: list[int]) -> list[str]:
            cmd = [
                sys.executable,
                str(Path(__file__).resolve()),
                "record",
                "--course", args.course,
                "--sessions", ",".join(str(n) for n in bucket),
                "--parallel", "1",
                "--no-queue-manifest",
                "--target-id", target_id,
                "--sink", sink_kw,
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
                subprocess.Popen(build_child_cmd(worker_targets[i]["id"], selected_sinks[i].keyword, buckets[i]))
            )
        rcs = [p.wait() for p in procs]
        print(f"[INFO] [PARALLEL-{n_workers}] Workers exited: {rcs}", flush=True)

        results: list[dict[str, Any]] = []
        for s_num in session_nums:
            s_name = f"S{s_num:02d}"
            m_path = course_dir / s_name / "manifest.json"
            if m_path.is_file():
                try:
                    m = json.loads(m_path.read_text(encoding="utf-8"))
                    results.append(
                        {
                            "session": s_name,
                            "status": "skipped_existing" if s_num in skipped_set else "ok",
                            "stop_reason": m.get("stop_reason"),
                            "visual_mode": m.get("visual_mode"),
                            "effective_speed": m.get("effective_speed"),
                            "lecture_captured_sec": m.get("lecture_captured_sec", 0.0),
                            "audio_sec": m.get("audio", {}).get("audio_sec", 0.0),
                            "sink_label": m.get("audio", {}).get("sink_label"),
                            "slides": len(m.get("slides", [])),
                            "blackboard": len(m.get("blackboard", [])),
                            "manifest_path": str(m_path),
                        }
                    )
                    continue
                except Exception as exc:
                    results.append({"session": s_name, "status": "manifest_error", "error": str(exc)})
                    continue
            sel_err_path = course_dir / s_name / "select_error.json"
            if sel_err_path.is_file():
                try:
                    err_data = json.loads(sel_err_path.read_text(encoding="utf-8"))
                    results.append(
                        {
                            "session": s_name,
                            "status": "select_failed",
                            "error": err_data.get("error"),
                        }
                    )
                    continue
                except Exception as exc:
                    results.append({"session": s_name, "status": "select_failed", "error": str(exc)})
                    continue
            results.append({"session": s_name, "status": "missing_manifest"})

        queue_data: dict[str, Any] = {
            "course": args.course,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "requested_sessions": session_nums,
            "parallel_workers": n_workers,
            "capture_backend": "cdp",
            "speed_hint": float(args.speed),
            "results": results,
        }
        queue_manifest_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n=== Parallel Queue Manifest saved: {queue_manifest_path} ===", flush=True)
        return 0 if all(rc == 0 for rc in rcs) else 1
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
    if not args.session and not args.sessions:
        print("[ERROR] Must specify either --session or --sessions.", file=sys.stderr)
        return 2

    session_nums = parse_session_list(args.sessions) if args.sessions else None
    stop_file = Path(args.stop_file) if args.stop_file else None
    if stop_file and stop_file.exists():
        stop_file.unlink()

    prof_dir = Path(args.profile_dir) if args.profile_dir else DEFAULT_PROFILE_DIR
    out_root = Path(args.out_root) if args.out_root else SESSIONS_DIR
    play_url_override = ""

    if args.auto_open_course and not args.headless_url and not args.target_id:
        play_url_override = open_hdu_course_play_center(port=args.port, course_keyword=args.course)
        print(f"[INFO] Auto-opened course '{args.course}' play-center URL.", flush=True)

    if args.parallel >= 2 and session_nums and len(session_nums) >= 2 and not args.target_id:
        par_rc = _run_parallel_queue(args, session_nums, play_url_override, prof_dir, stop_file)
        if par_rc >= 0:
            return par_rc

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
        )
        spawned_headless = True
        print(
            f"[INFO] Headless browser ready (pid={proc.pid}, port={args.port}, url={active_url[:100]})",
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

    try:
        cdp.enable_page()
        if spawned_headless:
            sink = pick_idle_virtual_sink(preferred_keyword=args.sink or None)
            target_kws = _build_target_keywords(sink)
            # Install MutationObserver + play() mute-gate BEFORE Vue mounts <video>
            # so 0.0s of audio leaks to headphones on page load.
            early_sink_state = cdp.install_audio_sink_hook(target_kws)
            print(
                f"[INFO] Early headless sink hook: target={early_sink_state.get('targetLabel')} "
                f"bound={early_sink_state.get('boundCount')} err={early_sink_state.get('lastError')}",
                flush=True,
            )
            cdp.wait_for_videos(timeout=45.0, require_ready=True, wait_hdu_ui=True)
            time.sleep(0.8)
            reuse_label = early_sink_state.get("targetLabel")
        else:
            init_tel = {}
            try:
                init_tel = cdp.get_player_telemetry()
            except Exception:
                init_tel = {}
            reuse_label = (init_tel.get("sinkState") or {}).get("targetLabel")
            sink = pick_idle_virtual_sink(
                preferred_keyword=args.sink or None,
                reuse_label=reuse_label,
            )
            target_kws = _build_target_keywords(sink)
        print(
            f"[INFO] Selected virtual sink: {sink.sink_label} "
            f"(idle={sink.idle}, peak={sink.peak:.4f}, reuse_label={reuse_label})",
            flush=True,
        )

        if spawned_headless:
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
            from_start = bool(args.from_start) if args.from_start is not None else False
            _record_single_session(
                args=args,
                cdp=cdp,
                target=target,
                session_name=args.session,
                session_dir=session_dir,
                sink=sink,
                target_kws=target_kws,
                active_backend=active_backend,
                from_start=from_start,
                stop_file=stop_file,
                hwnd=hwnd,
            )
        else:
            course_dir = out_root / args.course
            course_dir.mkdir(parents=True, exist_ok=True)
            queue_manifest_path = course_dir / "queue_manifest.json"
            queue_data: dict[str, Any] = {
                "course": args.course,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "requested_sessions": session_nums,
                "parallel_workers": 1,
                "capture_backend": active_backend,
                "speed_hint": float(args.speed),
                "results": [],
            }
            from_start = True if args.from_start is None else bool(args.from_start)
            had_select_failure = False
            if not spawned_headless:
                cdp.wait_for_videos(timeout=35.0, require_ready=False, wait_hdu_ui=True)
            for s_num in session_nums:
                if stop_file and stop_file.exists():
                    print("[INFO] stop_file detected; stopping queue before next session.", flush=True)
                    break
                s_name = f"S{s_num:02d}"
                s_dir = course_dir / s_name
                sel_err_path = s_dir / "select_error.json"
                if sel_err_path.exists():
                    try:
                        sel_err_path.unlink()
                    except Exception:
                        pass
                if args.resume and _is_session_completed(s_dir):
                    print(f"[RESUME] Skipping already-completed session {s_name}.", flush=True)
                    queue_data["results"].append({"session": s_name, "status": "skipped_existing", "manifest_path": str(s_dir / "manifest.json")})
                    if not args.no_queue_manifest:
                        queue_manifest_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
                    continue
                print(f"\n[QUEUE] Switching to session {s_name}...", flush=True)
                try:
                    sel = cdp.select_hdu_session(s_num, wait_seconds=35.0)
                    print(f"[QUEUE] Selected {s_name}: {sel}", flush=True)
                except Exception as exc:
                    had_select_failure = True
                    print(f"[ERROR] Failed to select {s_name}: {exc}", flush=True)
                    s_dir.mkdir(parents=True, exist_ok=True)
                    sel_err_path.write_text(
                        json.dumps({"session": s_name, "status": "select_failed", "error": str(exc)}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    queue_data["results"].append({"session": s_name, "status": "select_failed", "error": str(exc)})
                    if not args.no_queue_manifest:
                        queue_manifest_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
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
                )
                queue_data["results"].append(
                    {
                        "session": s_name,
                        "status": "ok",
                        "stop_reason": manifest.get("stop_reason"),
                        "visual_mode": manifest.get("visual_mode"),
                        "effective_speed": manifest.get("effective_speed"),
                        "lecture_captured_sec": manifest.get("lecture_captured_sec", 0.0),
                        "audio_sec": manifest.get("audio", {}).get("audio_sec", 0.0),
                        "sink_label": manifest.get("audio", {}).get("sink_label"),
                        "slides": len(manifest.get("slides", [])),
                        "blackboard": len(manifest.get("blackboard", [])),
                        "manifest_path": str(s_dir / "manifest.json"),
                    }
                )
                if not args.no_queue_manifest:
                    queue_manifest_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
                if manifest.get("stop_reason") in ("keyboard_interrupt", "stop_file"):
                    break
            if not args.no_queue_manifest:
                print(f"\n=== Queue Manifest saved: {queue_manifest_path} ===", flush=True)
            if had_select_failure:
                return 1
    finally:
        cdp.close()
        if spawned_headless and not args.keep_browser:
            print("[INFO] Closing spawned headless browser cleanly...", flush=True)
            close_cdp_browser(port=args.port, profile_dir=prof_dir, wait_seconds=8.0)
            try:
                proc.wait(timeout=3.0)
            except Exception:
                pass
    return 0


def cmd_sheets(args: argparse.Namespace) -> int:
    session_dir = Path(args.session_dir)
    manifest_path = session_dir / "manifest.json"
    if not manifest_path.is_file():
        print(f"[ERROR] manifest.json not found in {session_dir}", file=sys.stderr)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sheets = _rebuild_sheets(session_dir, manifest)
    manifest["sheets"] = sheets
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(sheets, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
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
                data = json.loads(m.read_text(encoding="utf-8"))
                print(
                    f"  {m.parent}: visual={data.get('visual_mode')} "
                    f"slides={len(data.get('slides', []))} bb={len(data.get('blackboard', []))} "
                    f"audio={data.get('audio', {}).get('audio_sec', 0):.1f}s"
                )
            except Exception:
                print(f"  {m.parent}: (unreadable manifest)")
    else:
        print("  (none yet)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HDU Smart Classroom background capture CLI.")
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
    pl.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (for nested sandbox environments)")
    pl.add_argument("--wait", action="store_true", help="Keep launcher alive until browser exits (use with daemon mode)")
    pl.set_defaults(func=cmd_launch)

    ph = sub.add_parser("handoff", help="Hand off active headed HDU tab to invisible headless Chromium.")
    ph.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    ph.add_argument("--port", type=int, default=DEFAULT_CDP_PORT)
    ph.add_argument("--url-match", default="course.hdu.edu.cn")
    ph.add_argument("--url", default="", help="Optional explicit URL override")
    ph.add_argument("--profile-dir", default="")
    ph.add_argument("--width", type=int, default=1920)
    ph.add_argument("--height", type=int, default=1080)
    ph.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (for nested sandbox environments)")
    ph.add_argument("--wait", action="store_true", help="Keep launcher alive until headless browser exits")
    ph.set_defaults(func=cmd_handoff)

    pr = sub.add_parser("record", help="Record silent virtual-sink audio + background PPT/BB.")
    pr.add_argument("--course", required=True)
    pr.add_argument("--session", default="", help="Single session ID (e.g. S39)")
    pr.add_argument("--sessions", default="", help="Batch session queue (e.g. '37,38,39' or '37-39')")
    pr.add_argument("--parallel", type=int, default=1, help="Concurrent virtual-sink workers for --sessions (1..8, clamped to available virtual sinks)")
    pr.add_argument("--resume", action="store_true", help="Skip sessions that already have a completed manifest.json (video_ended, no silence_alert)")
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
    pr.add_argument("--capture-backend", choices=["auto", "printwindow", "cdp"], default="auto")
    pr.add_argument("--handoff-headless", action="store_true", help="Close headed Chrome & relaunch active tab headless")
    pr.add_argument("--headless-url", default="", help="Launch headless Chrome directly to this URL")
    pr.add_argument("--keep-browser", action="store_true", help="Keep spawned headless browser alive after recording")
    pr.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (for nested sandbox environments)")
    pr.add_argument("--auto-config", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--auto-play", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--auto-pause", action=argparse.BooleanOptionalAction, default=True)
    pr.add_argument("--from-start", action=argparse.BooleanOptionalAction, default=None)
    pr.add_argument("--stop-file", default="")
    pr.set_defaults(func=cmd_record)

    ps = sub.add_parser("sheets", help="Rebuild contact sheets for a session folder.")
    ps.add_argument("--session-dir", required=True)
    ps.set_defaults(func=cmd_sheets)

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
