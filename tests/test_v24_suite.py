"""Comprehensive v2.4 reliability, timeline, audit, vision & notes-check test suite.

CI-safe unit tests (tests 01..09) run identically on Windows/Linux with zero hardware deps.
Test 10 runs headless Chrome on Windows to prove B1 fail-closed autoplay blocking live.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.audit import audit_course, resolve_session_relpath, select_representative_slides
from core.capture_state import (
    PlaybackProgressTracker,
    VersionedRunStore,
    allocate_worker_sinks,
    evaluate_capture_status,
    is_session_completed,
    resolve_single_session_policy,
)
from core.notes_check import build_read_plan, check_notes
from core.timeline import (
    audio_to_lecture,
    build_timeline,
    generate_review_html,
    lecture_to_audio,
    load_session_manifest,
)
from vision import blackboard
from vision.slide_dedup import SlideDeduplicator, classify_video_source, compute_slide_metrics
from vision.win32_capture import WindowHealthMonitor

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_OUT_DIR = PROJECT_ROOT / "tests" / "_artifacts"
_IS_CI = os.environ.get("CI", "").strip().lower() in ("1", "true", "yes")


def _cleanup(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _make_slide_img(seed: int = 0, text: str = "SLIDE", red_stroke: bool = False, clock: str = "10:00:00") -> Image.Image:
    im = Image.new("RGB", (640, 480), (245, 246, 248))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 60, 580, 400), outline=(40, 50, 70), width=3)
    d.text((80, 100 + (seed % 5) * 35), f"{text}-{seed}", fill=(20, 20, 20))
    d.text((510, 10), clock, fill=(30, 30, 30))
    if red_stroke:
        d.line((120, 260, 420, 260), fill=(230, 20, 20), width=8)
        d.ellipse((240, 200, 310, 270), outline=(230, 20, 20), width=6)
    return im


class V24SuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        TEST_OUT_DIR.mkdir(parents=True, exist_ok=True)

    def test_01_audit_offline_and_path_safety(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_audit_", dir=str(TEST_OUT_DIR)))
        try:
            course = tmp / "course"
            report = tmp / "report"
            # S01: complete legacy flat session with legacy Windows absolute path in manifest
            s1 = course / "S01"
            (s1 / "slides").mkdir(parents=True)
            _make_slide_img(1).save(s1 / "slides" / "slide_01.png")
            mp3_bytes = b"\x00" * 15000
            (s1 / "audio.mp3").write_bytes(mp3_bytes)
            (s1 / "manifest.json").write_text(
                json.dumps(
                    {
                        "course": "c",
                        "session": "S01",
                        "stop_reason": "video_ended",
                        "visual_mode": "v2_ok",
                        "effective_speed": 2.0,
                        "audio": {"audio_sec": 100.0, "file_bytes": len(mp3_bytes), "silence_alert": False, "max_rms": 1000.0},
                        "slides": [{"index": 1, "path": r"C:\old_host\sessions\c\S01\slides\slide_01.png", "t_start": 0, "t_end": 10, "frame_count": 3}],
                        "sync_points": [
                            {"wall_sec": 0, "audio_sec": 0, "video_currentTime": 0, "duration": 200, "playbackRate": 2.0, "paused": False, "ended": False},
                            {"wall_sec": 100, "audio_sec": 100, "video_currentTime": 200, "duration": 200, "playbackRate": 2.0, "paused": False, "ended": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (s1 / "notes.md").write_text("![ok](slides/slide_01.png)\n", encoding="utf-8")

            # S02: 3-byte corrupt MP3
            s2 = course / "S02"
            s2.mkdir(parents=True)
            (s2 / "audio.mp3").write_bytes(b"bad")
            (s2 / "manifest.json").write_text(
                json.dumps({"stop_reason": "video_ended", "audio": {"audio_sec": 10, "file_bytes": 3, "silence_alert": False}}),
                encoding="utf-8",
            )

            # S03: manifest-only (missing MP3)
            s3 = course / "S03"
            s3.mkdir(parents=True)
            (s3 / "manifest.json").write_text(
                json.dumps({"stop_reason": "video_ended", "audio": {"audio_sec": 10, "file_bytes": 50000, "silence_alert": False}}),
                encoding="utf-8",
            )

            # S04: select_error without explicit no-VOD hint
            s4 = course / "S04"
            s4.mkdir(parents=True)
            (s4 / "select_error.json").write_text(json.dumps({"error": "vids=[], emptyHint=''"}), encoding="utf-8")

            # Path traversal guard
            _, st_trav = resolve_session_relpath(s1, "../../etc/passwd")
            self.assertEqual(st_trav, "path_traversal")
            p_mig, st_mig = resolve_session_relpath(s1, r"C:\old_host\sessions\c\S01\slides\slide_01.png")
            self.assertEqual(st_mig, "ok_legacy_migrated")
            self.assertIsNotNone(p_mig)

            rep1 = audit_course(course, report, deep_audio=False)
            self.assertEqual(rep1["totals"]["sessions_total"], 4)
            by_id = {r["id"]: r for r in rep1["sessions"]}
            self.assertEqual(by_id["S01"]["status"], "complete")
            self.assertEqual(by_id["S02"]["status"], "failed")
            self.assertEqual(by_id["S03"]["status"], "failed")
            self.assertEqual(by_id["S04"]["status"], "select_failed")
            self.assertIn("待确认", by_id["S04"]["basis"])

            # Move whole course dir & rerun -> consistent results
            moved = tmp / "course_moved"
            shutil.move(str(course), str(moved))
            rep2 = audit_course(moved, tmp / "report_moved", deep_audio=False)
            self.assertEqual(rep2["status_counts"], rep1["status_counts"])

            # Repeat run on same report dir -> cache hits
            rep3 = audit_course(moved, tmp / "report_moved", deep_audio=False)
            self.assertEqual(rep3["totals"]["cache_hits"], 3)
        finally:
            _cleanup(tmp)

    def test_02_timeline_rollback_partial_tail_and_html_escape(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_tl_", dir=str(TEST_OUT_DIR)))
        try:
            # Playback rolls back once, then stays at the end.
            manifest = {
                "course": "示例课程<script>",
                "session": "S01",
                "effective_speed": 2.0,
                "audio": {"audio_sec": 120.0},
                "sync_points": [
                    {"wall_sec": 0, "audio_sec": 0, "video_currentTime": 0, "duration": 100, "playbackRate": 2.0, "paused": False, "ended": False},
                    {"wall_sec": 30, "audio_sec": 30, "video_currentTime": 60, "duration": 100, "playbackRate": 2.0, "paused": False, "ended": False},
                    {"wall_sec": 37, "audio_sec": 37, "video_currentTime": 74, "duration": 100, "playbackRate": 2.0, "paused": False, "ended": False},
                    {"wall_sec": 39, "audio_sec": 39, "video_currentTime": 60, "duration": 100, "playbackRate": 2.0, "paused": False, "ended": False},
                    {"wall_sec": 59, "audio_sec": 59, "video_currentTime": 100, "duration": 100, "playbackRate": 2.0, "paused": False, "ended": False},
                    {"wall_sec": 120, "audio_sec": 120, "video_currentTime": 100, "duration": 100, "playbackRate": 2.0, "paused": True, "ended": False},
                ],
            }
            tl = build_timeline(manifest)
            self.assertEqual(len(tl["rollbacks"]), 1)
            # Rewatch counted ONCE -> covered = 100s, NOT 114s
            self.assertAlmostEqual(tl["coverage"]["covered_lecture_sec"], 100.0, delta=0.5)
            self.assertAlmostEqual(tl["coverage"]["tail_stationary_sec"], 61.0, delta=0.5)
            # Lookup lecture 60s -> TWO candidates!
            cands = lecture_to_audio(tl, 60.0)
            self.assertEqual(len(cands), 2)
            # Zero extrapolation past audio end / before start
            self.assertEqual(audio_to_lecture(tl, -5.0)["status"], "out_of_range")
            self.assertEqual(audio_to_lecture(tl, 130.0)["status"], "out_of_range")
            # A timestamp outside a partial clip has no matching audio.
            partial_tl = build_timeline(
                {
                    "audio": {"audio_sec": 10.0},
                    "sync_points": [
                        {"wall_sec": 0, "audio_sec": 0, "video_currentTime": 500, "duration": 2800, "playbackRate": 1.0, "paused": False, "ended": False},
                        {"wall_sec": 10, "audio_sec": 10, "video_currentTime": 510, "duration": 2800, "playbackRate": 1.0, "paused": False, "ended": False},
                    ],
                }
            )
            self.assertEqual(lecture_to_audio(partial_tl, 100.0), [])
            # XSS escaping in review.html
            html_path = generate_review_html(
                {"course": "A<script>alert(1)</script>", "session": "S01"},
                tl,
                tmp / "review.html",
                evidence_items=[{"id": "e1", "claim": "<img src=x onerror=alert(1)>", "verification": "verified", "anchors": [{"lecture_s": [60], "audio_s": [30]}]}],
            )
            raw_html = html_path.read_text(encoding="utf-8")
            self.assertNotIn("<script>alert(1)</script>", raw_html)
            self.assertNotIn("<img src=x", raw_html)
        finally:
            _cleanup(tmp)

    def test_03_b2_sink_allocator_strict(self) -> None:
        sinks = [
            SimpleNamespace(keyword="Steam", sink_label="Steam Speakers", render_index=1, active=True, muted=False, idle=False),
            SimpleNamespace(keyword="NetEase", sink_label="NetEase Speakers", render_index=2, active=True, muted=False, idle=True),
            SimpleNamespace(keyword="VM1", sink_label="VM Aux", render_index=3, active=True, muted=False, idle=True),
        ]
        # Busy Steam is skipped when allocating 2 idle workers
        alloc = allocate_worker_sinks(sinks, 2)
        self.assertEqual([s.render_index for s in alloc], [2, 3])
        # Strict keyword rejects busy sink
        with self.assertRaises(RuntimeError):
            allocate_worker_sinks(sinks, 1, preferred_keyword="Steam", strict=True)
        # Owned label allows reuse
        reused = allocate_worker_sinks(sinks, 1, preferred_keyword="Steam", owned_labels={"Steam Speakers"}, strict=True)
        self.assertEqual(reused[0].render_index, 1)
        # Missing sink raises in strict mode
        with self.assertRaises(RuntimeError):
            allocate_worker_sinks(sinks, 1, preferred_keyword="DoesNotExist", strict=True)

    def test_04_b3_single_session_policy(self) -> None:
        p1 = resolve_single_session_policy("S10", is_hdu_target=True, current_page=False, from_start_flag=None)
        self.assertTrue(p1["require_select"])
        self.assertEqual(p1["session_num"], 10)
        self.assertTrue(p1["from_start"])

        p2 = resolve_single_session_policy("S10_clip", is_hdu_target=True, current_page=True, from_start_flag=None)
        self.assertFalse(p2["require_select"])
        self.assertFalse(p2["from_start"])

    def test_05_b4_stall_tracker_synthetic_clock(self) -> None:
        # Case A: Stuck player that ONLY advances +0.25s when nudged -> MUST STILL ABORT at 75s!
        t = 0.0
        tr = PlaybackProgressTracker(start_now=0.0, expected_speed=2.0)
        cur_v = 100.0
        aborted = None
        for _ in range(100):
            t += 2.0
            res = tr.update(
                t,
                start_wall=0.0,
                audio_sec=t,
                primary_video={"currentTime": cur_v, "duration": 2000.0, "paused": False, "ended": False, "seeking": False, "readyState": 2},
                cdp_ok=True,
                expected_playing=True,
            )
            if res["action"] == "nudge":
                cur_v += 0.25  # fake seek progress from nudge
            elif res["action"] == "abort":
                aborted = (t, res["stop_reason"], tr.nudge_count)
                break
        self.assertIsNotNone(aborted)
        self.assertEqual(aborted[1], "stalled_buffering")
        self.assertEqual(aborted[2], 2)
        self.assertLessEqual(aborted[0], 80.0)

        # Case B: readyState=1 stuck -> STILL aborts at 75s
        tr2 = PlaybackProgressTracker(start_now=0.0)
        res_low = tr2.update(
            76.0,
            start_wall=0.0,
            audio_sec=76.0,
            primary_video={"currentTime": 50.0, "duration": 2000.0, "paused": False, "ended": False, "seeking": False, "readyState": 1},
            cdp_ok=True,
            expected_playing=True,
        )
        self.assertEqual(res_low["action"], "abort")
        self.assertEqual(res_low["stop_reason"], "stalled_buffering")

        # Case C: A pause within the end margin should count as video_ended.
        tr3 = PlaybackProgressTracker(start_now=0.0, near_end_margin_s=10.0, near_end_hold_s=5.0)
        r1 = tr3.update(10.0, start_wall=0.0, audio_sec=10.0, primary_video={"currentTime": 2813.0, "duration": 2820.72, "paused": True, "ended": False, "readyState": 2}, cdp_ok=True, expected_playing=True)
        r2 = tr3.update(15.5, start_wall=0.0, audio_sec=15.5, primary_video={"currentTime": 2813.0, "duration": 2820.72, "paused": True, "ended": False, "readyState": 2}, cdp_ok=True, expected_playing=True)
        self.assertEqual(r1["action"], "continue")
        self.assertEqual(r2["action"], "stop")
        self.assertEqual(r2["stop_reason"], "video_ended")

        # Case D: 15s CDP disconnect -> abort cdp_disconnected
        tr4 = PlaybackProgressTracker(start_now=0.0, cdp_disconnect_abort_s=15.0)
        tr4.update(1.0, start_wall=0.0, audio_sec=1.0, primary_video=None, cdp_ok=False, expected_playing=True)
        r_disc = tr4.update(17.0, start_wall=0.0, audio_sec=17.0, primary_video=None, cdp_ok=False, expected_playing=True)
        self.assertEqual(r_disc["stop_reason"], "cdp_disconnected")

    def test_06_b5_b6_status_and_versioned_runs(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_runs_", dir=str(TEST_OUT_DIR)))
        try:
            s_dir = tmp / "S01"
            # Healthy run 1
            r1 = VersionedRunStore.prepare_run_dir(s_dir, "run_ok")
            (r1 / "audio.mp3").write_bytes(b"\x00" * 20000)
            m1 = {
                "run_id": "run_ok",
                "stop_reason": "video_ended",
                "visual_mode": "v2_ok",
                "audio": {"out_mp3_path": "audio.mp3", "file_bytes": 20000, "audio_sec": 100.0, "max_rms": 1000.0, "writer_error": None, "ffmpeg_returncode": 0, "dropped_sec": 0.0, "drain_timeout": False, "silence_alert": False},
            }
            VersionedRunStore.atomic_write_json(r1 / "manifest.json", m1)
            v1 = evaluate_capture_status(m1, r1)
            self.assertEqual(v1["capture_status"], "complete")
            self.assertEqual(v1["exit_code"], 0)
            self.assertTrue(VersionedRunStore.promote_run(s_dir, "run_ok", v1["capture_status"]))
            self.assertTrue(is_session_completed(s_dir))

            # Failed run 2 (dropped audio / ffmpeg rc=1) MUST NOT overwrite current.json!
            r2 = VersionedRunStore.prepare_run_dir(s_dir, "run_bad")
            (r2 / "audio.mp3").write_bytes(b"\x00" * 20000)
            m2 = {
                "run_id": "run_bad",
                "stop_reason": "video_ended",
                "audio": {"out_mp3_path": "audio.mp3", "file_bytes": 20000, "audio_sec": 100.0, "max_rms": 1000.0, "writer_error": "BrokenPipeError", "ffmpeg_returncode": 1, "dropped_sec": 5.2, "drain_timeout": True},
            }
            v2 = evaluate_capture_status(m2, r2)
            self.assertEqual(v2["capture_status"], "failed")
            self.assertEqual(v2["exit_code"], 1)
            self.assertFalse(VersionedRunStore.promote_run(s_dir, "run_bad", v2["capture_status"]))

            # current.json still points to run_ok!
            _, loaded_path, cap_id = load_session_manifest(s_dir)
            self.assertEqual(cap_id, "run_ok")
            self.assertTrue(loaded_path.parent.name == "run_ok")
        finally:
            _cleanup(tmp)

    def test_07_vision_health_ink_osd_rep_slides_and_bb_cache(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_vis_", dir=str(TEST_OUT_DIR)))
        try:
            # Static PPT in CDP mode with advancing clock MUST stay v2_ok > 15s
            hm = WindowHealthMonitor(frozen_seconds=15.0, min_bad_frames=3)
            slide = _make_slide_img(1)
            for t in range(0, 65, 2):
                hm.update("ok", slide, audio_active=True, paused=False, video_frames=t * 15, video_progressing=True, capture_backend="cdp", now=float(t))
            self.assertEqual(hm.visual_mode, "v2_ok")
            self.assertFalse(hm.had_fallback)

            # Solid vanish triggers fallback then recovers cleanly while preserving anomaly log
            dark = Image.new("RGB", (320, 240), (20, 20, 20))
            for i in range(4):
                hm.update("ok", dark, True, False, capture_backend="cdp", now=float(70 + i))
            self.assertEqual(hm.visual_mode, "fallback_v3")
            for i in range(4):
                hm.update("ok", slide, True, False, video_progressing=True, capture_backend="cdp", now=float(80 + i))
            self.assertEqual(hm.visual_mode, "v2_ok")
            self.assertTrue(hm.had_fallback)
            self.assertIsNotNone(hm.anomalies[0]["end_wall"])

            # 1-frame ink before flip is PRESERVED
            dd = SlideDeduplicator(tmp / "slides", ink_debounce_frames=2)
            base_s = _make_slide_img(1, "BASE", red_stroke=False)
            ink_s = _make_slide_img(1, "BASE", red_stroke=True)
            next_s = Image.new("RGB", (640, 480), (20, 60, 120))
            dd.process_frame(base_s, 0.0)
            dd.process_frame(ink_s, 2.0)  # only 1 frame before flip!
            ev = dd.process_frame(next_s, 4.0)
            self.assertEqual(ev, "flip")
            recs = dd.finalize()
            self.assertTrue(recs[0].has_annotations)

            # OSD clock mask ignores ticking clock
            c1 = _make_slide_img(1, "SAME", clock="10:00:01")
            c2 = _make_slide_img(1, "SAME", clock="10:59:59")
            m_nomask = compute_slide_metrics(c1, c2, mask_osd=False)
            m_mask = compute_slide_metrics(c1, c2, mask_osd=True)
            self.assertLessEqual(m_mask["mad"], m_nomask["mad"])

            # Source classifier
            self.assertEqual(classify_video_source(base_s)["role"], "direct_ppt")

            # Representative slide selector keeps 100% cited slides
            fake_manifest = {
                "slides": [{"index": i, "t_start": i * 2.0, "t_end": i * 2.0 + 1.0, "frame_count": 1} for i in range(1, 51)]
            }
            rep = select_representative_slides(fake_manifest, cited_slide_indices={3, 17, 42})
            self.assertEqual(rep["cited_retained"], 3)
            self.assertLess(rep["kept"], 20)

            # Blackboard median cache cuts compute_temporal_median calls significantly with identical output
            call_count = 0
            orig_med = blackboard.compute_temporal_median

            def counting_med(frames):
                nonlocal call_count
                call_count += 1
                return orig_med(frames)

            cam = Image.new("RGB", (320, 200), (25, 55, 35))
            d = ImageDraw.Draw(cam)
            d.line((60, 60, 260, 60), fill=(240, 240, 240), width=3)
            with mock.patch.object(blackboard, "compute_temporal_median", side_effect=counting_med):
                bt = blackboard.BlackboardTracker(tmp / "bb", min_sample_interval_sec=0.0, stability_frames_req=2, adaptive_roi=False, skip_bright_screens=False)
                for i in range(12):
                    bt.process_frame(cam, float(i * 4))
                bt.finalize()
            # Without caching, 12 frames with min_median_frames=3 makes ~20 calls; with caching, ~10!
            self.assertLessEqual(call_count, 12)
        finally:
            _cleanup(tmp)

    def test_08_notes_check_validator_catches_errors(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_nc_", dir=str(TEST_OUT_DIR)))
        try:
            s_dir = tmp / "S01"
            (s_dir / "slides").mkdir(parents=True)
            _make_slide_img(1).save(s_dir / "slides" / "slide_01.png")
            (s_dir / "audio.mp3").write_bytes(b"\x00" * 12000)
            (s_dir / "manifest.json").write_text(
                json.dumps({"course": "c", "session": "S01", "audio": {"audio_sec": 60.0}, "slides": [{"index": 1, "path": "slides/slide_01.png", "t_start": 0, "t_end": 60, "frame_count": 5}], "sync_points": [{"wall_sec": 0, "audio_sec": 0, "video_currentTime": 0, "duration": 120, "playbackRate": 2.0, "paused": False, "ended": False}, {"wall_sec": 60, "audio_sec": 60, "video_currentTime": 120, "duration": 120, "playbackRate": 2.0, "paused": False, "ended": True}]}),
                encoding="utf-8",
            )
            p_dir = tmp / "pilot"
            build_read_plan(s_dir, p_dir)
            (p_dir / "evidence.jsonl").write_text(
                json.dumps({"id": "e-cond", "session": "S01", "capture_id": "legacy", "kind": "exam_hint", "claim": "x", "qualifier": "若由老师命题", "verification": "verified", "anchors": [{"lecture_s": [10], "audio_s": [5]}], "role": "solution_check", "slide_refs": ["slide_01.png"]}) + "\n",
                encoding="utf-8",
            )
            (p_dir / "notes.md").write_text(
                "## 例题\n先画，见 [图](slides/slide_01.png) 与 [坏](missing.png)\n这道题必考！(e-cond)\n<details><summary>答</summary>ok</details>\n",
                encoding="utf-8",
            )
            res = check_notes(p_dir, source_root=tmp)
            rules = {e["rule"] for e in res["errors"]}
            self.assertFalse(res["ok"])
            self.assertIn("read_plan_unread_window", rules)
            self.assertIn("broken_link", rules)
            self.assertIn("overstated_strong_claim", rules)
            self.assertIn("prompt_solution_spoiler", rules)
        finally:
            _cleanup(tmp)

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome")
    def test_09_b1_fail_closed_autoplay_missing_sink_e2e(self) -> None:
        from browser.cdp_bridge import CDPClient, find_free_port, find_page_target, launch_hdu_browser

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg missing")
        tmp = Path(tempfile.mkdtemp(prefix="v24_b1_", dir=str(TEST_OUT_DIR)))
        prof = tmp / "prof"
        mp4_path = tmp / "tone.mp4"
        subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(mp4_path),
            ],
            check=True,
        )
        mp4_bytes = mp4_path.read_bytes()
        html = """<!doctype html><html><body>
          <video id="v" src="/t.mp4" autoplay playsinline></video>
          <script>window.__playErr = null; setTimeout(() => { document.getElementById('v').play().catch(e => { window.__playErr = String(e); }); }, 200);</script>
        </body></html>"""

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                b, ct = (mp4_bytes, "video/mp4") if self.path == "/t.mp4" else (html.encode("utf-8"), "text/html")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()
        proc = launch_hdu_browser(
            url="about:blank",
            browser="chrome",
            port=cdp_port,
            profile_dir=prof,
            window_size=(800, 600),
            headless=True,
        )
        try:
            tgt = find_page_target(port=cdp_port, url_match="", wait_seconds=10.0)
            cdp = CDPClient(tgt["webSocketDebuggerUrl"], timeout=10.0)
            try:
                cdp.enable_page()
                # Install hook targeting a NON-EXISTENT sink BEFORE navigation!
                cdp.install_audio_sink_hook(["__NON_EXISTENT_VIRTUAL_SINK_9999__"], strict=True)
                cdp.navigate(f"http://127.0.0.1:{http_port}/")
                import time
                time.sleep(1.5)
                tel = cdp.get_player_telemetry()
                state = tel.get("sinkState") or {}
                v = (tel.get("videos") or [{}])[0]
                self.assertGreaterEqual(int(state.get("blockedCount", 0)), 1, f"state={state}")
                self.assertTrue(bool(v.get("muted")), f"video must stay muted when sink missing: {v}")
                self.assertTrue(bool(v.get("paused")), f"video must stay paused when sink missing: {v}")
                self.assertEqual(state.get("lastError"), "target_sink_not_found")
                print(f"[PASS] B1 fail-closed autoplay E2E: blocked={state.get('blockedCount')} muted={v.get('muted')} paused={v.get('paused')}")
            finally:
                cdp.close()
        finally:
            try:
                from browser.cdp_bridge import close_cdp_browser
                close_cdp_browser(port=cdp_port, profile_dir=prof, wait_seconds=5.0)
            except Exception:
                pass
            try:
                proc.wait(timeout=4.0)
            except Exception:
                proc.kill()
            httpd.shutdown()
            httpd.server_close()
            _cleanup(tmp)


class TestHardeningRegressions(unittest.TestCase):
    """Regression checks for production hardening, bounds, and pure-stdlib CLI imports."""

    @classmethod
    def setUpClass(cls) -> None:
        TEST_OUT_DIR.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if TEST_OUT_DIR.is_dir() and not any(TEST_OUT_DIR.iterdir()):
            TEST_OUT_DIR.rmdir()

    def test_promote_run_guards_corrupt_pointer(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v24_ptr_", dir=str(TEST_OUT_DIR)))
        try:
            s_dir = tmp / "S01"
            r_part = VersionedRunStore.prepare_run_dir(s_dir, "run_part", create_sheets=False)
            VersionedRunStore.atomic_write_json(
                r_part / "manifest.json",
                {"capture_status": "partial", "audio": {"out_mp3_path": "audio.mp3"}, "slides": []},
            )
            (r_part / "audio.mp3").write_bytes(b"\x00" * 100)

            r_ok = VersionedRunStore.prepare_run_dir(s_dir, "run_ok", create_sheets=False)
            VersionedRunStore.atomic_write_json(
                r_ok / "manifest.json",
                {"capture_status": "complete", "audio": {"out_mp3_path": "audio.mp3"}, "slides": []},
            )
            (r_ok / "audio.mp3").write_bytes(b"\x00" * 100)

            for text in ("{corrupt-json", "[]", "null", "{}", '{"capture_status":"unknown"}'):
                with self.subTest(pointer=text):
                    (s_dir / "current.json").write_text(text, encoding="utf-8")
                    self.assertFalse(VersionedRunStore.promote_run(s_dir, "run_part", "partial"))
                    self.assertEqual((s_dir / "current.json").read_text(encoding="utf-8"), text)
            self.assertTrue(VersionedRunStore.promote_run(s_dir, "run_ok", "complete"))
            self.assertEqual(json.loads((s_dir / "current.json").read_text(encoding="utf-8"))["run_id"], "run_ok")

            # Also guard unreadable legacy flat manifest against partial/failed overwrite
            leg = tmp / "S02"
            r_leg_part = VersionedRunStore.prepare_run_dir(leg, "run_part", create_sheets=False)
            VersionedRunStore.atomic_write_json(
                r_leg_part / "manifest.json",
                {"capture_status": "partial", "audio": {"out_mp3_path": "audio.mp3"}, "slides": []},
            )
            (r_leg_part / "audio.mp3").write_bytes(b"\x00" * 100)
            for text in ("{corrupt-legacy", "[]", "{}", '{"audio":true}'):
                with self.subTest(legacy=text):
                    (leg / "manifest.json").write_text(text, encoding="utf-8")
                    self.assertFalse(VersionedRunStore.promote_run(leg, "run_part", "partial"))
                    self.assertFalse((leg / "current.json").exists())
            self.assertTrue(VersionedRunStore.promote_run(leg, "run_part", "partial", force=True))
        finally:
            _cleanup(tmp)

    def test_bounded_stderr_drainer_caps_memory_and_keeps_tail(self) -> None:
        import io

        from core.video_ingest import spawn_bounded_stderr_drainer

        tail_marker = b"mean_volume: -18.5 dB\nmax_volume: -2.0 dB\n"
        payload = (b"A" * 5000) + (b"B" * 20000) + tail_marker
        t, get_bytes = spawn_bounded_stderr_drainer(io.BytesIO(payload), max_bytes=1024, tail_bytes=256)
        t.join(timeout=5.0)
        out = get_bytes()
        self.assertLessEqual(len(out), 1024 + 256)
        self.assertTrue(out.startswith(b"A" * 1024))
        self.assertTrue(out.endswith(tail_marker))

        t2, get_head = spawn_bounded_stderr_drainer(io.BytesIO(payload), max_bytes=512)
        t2.join(timeout=5.0)
        self.assertEqual(get_head(), b"A" * 512)

    def test_keepalive_pool_drop_and_context_manager(self) -> None:
        from core.mp4_sparse import _KeepAlivePool

        closed: list[str] = []

        class _DummyConn:
            def __init__(self, tag: str) -> None:
                self.tag = tag

            def close(self) -> None:
                closed.append(self.tag)

        c1, c2 = _DummyConn("a"), _DummyConn("b")
        origin1 = ("https", "one.example", 443)
        origin2 = ("https", "two.example", 443)
        with _KeepAlivePool() as pool:
            pool._get_map()[origin1] = c1  # type: ignore[assignment]
            pool._get_map()[origin2] = c2  # type: ignore[assignment]
            pool._all_conns.update({c1, c2})  # type: ignore[arg-type]
            pool._drop(origin1)
            self.assertNotIn(c1, pool._all_conns)
            self.assertEqual(closed, ["a"])
        self.assertEqual(closed, ["a", "b"])
        self.assertFalse(pool._get_map())

    def test_rebuild_session_sheets_clean_writes_separate_dir_and_filters_blank_bb(self) -> None:
        from core.video_ingest import rebuild_session_sheets

        tmp = Path(tempfile.mkdtemp(prefix="v24_rsh_", dir=str(TEST_OUT_DIR)))
        try:
            (tmp / "slides").mkdir(parents=True)
            (tmp / "blackboard").mkdir(parents=True)
            _make_slide_img(1, "SLIDE 1").save(tmp / "slides" / "slide_01.png")

            blank_bb = Image.new("RGB", (480, 320), (30, 60, 40))
            blank_bb.save(tmp / "blackboard" / "bb_01_enh.png")

            ink_bb = Image.new("RGB", (480, 320), (30, 60, 40))
            d = ImageDraw.Draw(ink_bb)
            for y in range(60, 220, 30):
                d.line((50, y, 420, y), fill=(245, 245, 245), width=6)
            ink_bb.save(tmp / "blackboard" / "bb_02_enh.png")

            manifest = {
                "slides": [{"index": 1, "path": "slides/slide_01.png", "t_start": 0.0, "t_end": 30.0}],
                "blackboard": [
                    {"index": 1, "enhanced_path": "blackboard/bb_01_enh.png", "lecture_ts": 5.0},
                    {"index": 2, "enhanced_path": "blackboard/bb_02_enh.png", "lecture_ts": 20.0},
                ],
            }
            res = rebuild_session_sheets(tmp, manifest, clean=True)
            self.assertFalse((tmp / "sheets").exists())
            self.assertTrue(all(p.startswith("sheets_clean/") for p in res["ppt_sheets"] + res["bb_sheets"]))
            self.assertEqual(len(res["bb_sheets"]), 1)

            # Verify blank BB#01 was filtered out while BB#02 remained
            from vision.contact_sheet import filter_blackboard_for_sheets

            kept_bb, stats = filter_blackboard_for_sheets(manifest["blackboard"], tmp)
            self.assertEqual(stats["blank_dropped"], 1)
            self.assertEqual([b["index"] for b in kept_bb], [2])
        finally:
            _cleanup(tmp)

    def test_cli_version_matches_package_metadata(self) -> None:
        import tomllib

        project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        version = subprocess.check_output(
            [sys.executable, "-S", "hdu_capture.py", "--version"], cwd=PROJECT_ROOT, text=True, timeout=15
        )
        self.assertEqual(version.strip(), f"hdu-capture {project['version']}")

    def test_no_production_asserts_and_stdlib_cli_import(self) -> None:
        import ast

        root = Path(__file__).resolve().parent.parent
        py_files = [root / "hdu_capture.py"]
        for sub in ("core", "audio", "browser", "vision"):
            py_files.extend(sorted((root / sub).glob("*.py")))
        hits: list[str] = []
        for f in py_files:
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    hits.append(f"{f.relative_to(root)}:{node.lineno}")
        self.assertEqual(hits, [], f"Production assert found: {hits}")

        proc = subprocess.run(
            [
                sys.executable,
                "-S",
                "-c",
                "import sys; import hdu_capture; "
                "bad = [m for m in ('PIL', 'numpy', 'pyaudio', 'pyaudiowpatch') if m in sys.modules]; "
                "print(','.join(bad))",
            ],
            cwd=str(root),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.stdout.strip(), "", f"Non-stdlib import leaked into CLI startup: {proc.stdout!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
