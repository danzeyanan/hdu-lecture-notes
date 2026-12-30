"""Automated test suite for v3.0 direct dual-MP4 `ingest` and `fetch` pipeline.

Generates compact synthetic 1920x1080 PPT & 1280x720 chalkboard MP4s via FFmpeg.
Tests 01..04 run cleanly in CI (no browser or virtual audio sink needed).
Test 05 runs headless muted Chrome on Windows against a local mock dual-video page.
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.audit import audit_course
from core.capture_state import is_session_completed
from core.notes_check import build_read_plan
from core.timeline import build_timeline, load_session_manifest
from core.video_ingest import (
    choose_audio_source,
    classify_video_files,
    download_media_file,
    probe_video_file,
)
from hdu_capture import main as cli_main

TEST_OUT_DIR = PROJECT_ROOT / "tests" / "_artifacts"
_IS_CI = os.environ.get("CI", "").strip().lower() in ("1", "true", "yes") or sys.platform != "win32"


def _cleanup(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _has_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_ppt_frame(slide_num: int, *, red_pen: bool = False) -> Image.Image:
    im = Image.new("RGB", (1920, 1080), (247, 248, 250))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, 1920, 110), fill=(24, 58, 120))
    d.rectangle((90, 180, 1830, 960), outline=(55, 65, 85), width=4)
    if slide_num == 1:
        d.rectangle((180, 260, 760, 520), fill=(220, 232, 248), outline=(40, 80, 160), width=4)
        d.text((220, 320), "SLIDE 1: ORTHOGRAPHIC PROJECTION", fill=(20, 24, 32))
    else:
        d.ellipse((320, 280, 860, 820), fill=(235, 242, 232), outline=(40, 120, 60), width=6)
        d.text((980, 360), "SLIDE 2: SECTION VIEW", fill=(20, 24, 32))
        if red_pen:
            d.line((960, 480, 1540, 480), fill=(230, 20, 20), width=16)
            d.ellipse((1180, 520, 1380, 720), outline=(230, 20, 20), width=14)
    return im


def _make_teacher_frame(lecturer_x: int | None = None) -> Image.Image:
    im = Image.new("RGB", (1280, 720), (30, 64, 46))
    d = ImageDraw.Draw(im)
    # Left wall & projection margin so adaptive ROI locks onto right-side chalkboard
    d.rectangle((0, 0, 420, 720), fill=(170, 174, 180))
    # Faint chalk equations
    for y in (160, 240, 320, 400):
        d.line((540, y, 1080, y), fill=(175, 200, 182), width=6)
    d.rectangle((560, 460, 920, 600), outline=(182, 206, 188), width=5)
    if lecturer_x is not None:
        d.rectangle((lecturer_x, 120, lecturer_x + 110, 700), fill=(40, 35, 35))
    return im


def _encode_frames_mp4(
    frames: list[Image.Image],
    out_mp4: Path,
    *,
    fps: int = 1,
    audio_mode: str = "silent",
) -> None:
    """Encode PIL frames to H.264 + AAC MP4 (`silent` or `tone440`)."""
    with tempfile.TemporaryDirectory(prefix="enc_frames_") as td:
        td_path = Path(td)
        for i, im in enumerate(frames):
            im.save(td_path / f"f_{i:04d}.png", format="PNG")
        dur_s = max(1, len(frames) / float(fps))
        audio_input = (
            "anullsrc=r=44100:cl=mono"
            if audio_mode == "silent"
            else "sine=frequency=440:sample_rate=44100"
        )
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-framerate",
            str(fps),
            "-i",
            str(td_path / "f_%04d.png"),
            "-f",
            "lavfi",
            "-t",
            f"{dur_s:.2f}",
            "-i",
            audio_input,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            str(out_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg encode failed: {proc.stderr}")


def _make_dual_fixtures(base_dir: Path) -> tuple[Path, Path]:
    base_dir.mkdir(parents=True, exist_ok=True)
    ppt_mp4 = base_dir / "ppt_1080p.mp4"
    teacher_mp4 = base_dir / "teacher_720p.mp4"

    # 8s PPT at 1fps: 3s slide 1, 2s slide 2 clean, 3s slide 2 + red pen
    ppt_frames = [
        _make_ppt_frame(1),
        _make_ppt_frame(1),
        _make_ppt_frame(1),
        _make_ppt_frame(2, red_pen=False),
        _make_ppt_frame(2, red_pen=False),
        _make_ppt_frame(2, red_pen=True),
        _make_ppt_frame(2, red_pen=True),
        _make_ppt_frame(2, red_pen=True),
    ]
    _encode_frames_mp4(ppt_frames, ppt_mp4, fps=1, audio_mode="silent")

    # 8s teacher chalkboard at 1fps (lecturer moves across frames) + 440Hz audible track
    positions = [560, 680, 820, 960, 560, 740, 900, 1020]
    teacher_frames = [_make_teacher_frame(x) for x in positions]
    _encode_frames_mp4(teacher_frames, teacher_mp4, fps=1, audio_mode="tone440")
    return ppt_mp4, teacher_mp4


class _RangeTruncateHandler(http.server.BaseHTTPRequestHandler):
    payload: bytes = b""
    hit_count: int = 0
    seen_ranges: list[str] = []
    seen_cookies: list[str] = []

    def log_message(self, format: str, *args) -> None:
        pass

    def do_GET(self) -> None:
        cls = self.__class__
        cls.hit_count += 1
        cookie = self.headers.get("Cookie", "")
        if cookie:
            cls.seen_cookies.append(cookie)
        rng = self.headers.get("Range")
        if rng:
            cls.seen_ranges.append(rng)
            m = re.match(r"bytes=(\d+)-(\d*)", rng.strip())
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(cls.payload) - 1
                end = min(end, len(cls.payload) - 1)
                chunk = cls.payload[start : end + 1]
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(cls.payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(chunk)
                return

        # First non-Range GET truncates halfway to force Range resume!
        total = len(cls.payload)
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()
        if cls.hit_count == 1:
            half = total // 2
            self.wfile.write(cls.payload[:half])
            self.wfile.flush()
            self.connection.close()
        else:
            self.wfile.write(cls.payload)


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        pass


class _ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


@unittest.skipUnless(_has_ffmpeg(), "Requires ffmpeg and ffprobe on PATH")
class V30Mp4IngestTests(unittest.TestCase):
    fixtures_dir: Path
    ppt_mp4: Path
    teacher_mp4: Path

    @classmethod
    def setUpClass(cls) -> None:
        TEST_OUT_DIR.mkdir(parents=True, exist_ok=True)
        cls.fixtures_dir = Path(tempfile.mkdtemp(prefix="v30_fix_", dir=str(TEST_OUT_DIR)))
        cls.ppt_mp4, cls.teacher_mp4 = _make_dual_fixtures(cls.fixtures_dir)

    @classmethod
    def tearDownClass(cls) -> None:
        _cleanup(cls.fixtures_dir)

    def test_01_probe_classify_and_audio_selection(self) -> None:
        ppt_info = probe_video_file(self.ppt_mp4)
        teacher_info = probe_video_file(self.teacher_mp4)
        self.assertEqual(ppt_info["video"]["width"], 1920)
        self.assertEqual(ppt_info["video"]["height"], 1080)
        self.assertEqual(teacher_info["video"]["width"], 1280)
        self.assertEqual(teacher_info["video"]["height"], 720)

        # Pass in reversed order to verify role auto-classification
        chosen_ppt, chosen_teacher, meta = classify_video_files([self.teacher_mp4, self.ppt_mp4])
        self.assertFalse(meta["single_stream"])
        self.assertEqual(chosen_ppt, self.ppt_mp4.resolve())
        self.assertEqual(chosen_teacher, self.teacher_mp4.resolve())

        # Auto audio selection picks audible teacher track over silent PPT track
        role, src_path, _ = choose_audio_source(ppt_info, teacher_info, preference="auto")
        self.assertEqual(role, "teacher")
        self.assertEqual(src_path, self.teacher_mp4.resolve())

        # Explicit preference honored when audio exists
        role_p, src_p, _ = choose_audio_source(ppt_info, teacher_info, preference="ppt")
        self.assertEqual(role_p, "ppt")
        self.assertEqual(src_p, self.ppt_mp4.resolve())

    def test_02_ingest_dual_mp4_and_v24_compat(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v30_ing_", dir=str(TEST_OUT_DIR)))
        try:
            out_root = tmp / "sessions"
            rc = cli_main(
                [
                    "ingest",
                    "--course",
                    "TestCourse",
                    "--session",
                    "S01",
                    "--video",
                    str(self.teacher_mp4),
                    "--video",
                    str(self.ppt_mp4),
                    "--out-root",
                    str(out_root),
                    "--fps",
                    "1.0",
                    "--bb-fps",
                    "1.0",
                ]
            )
            self.assertEqual(rc, 0)

            s_dir = out_root / "TestCourse" / "S01"
            self.assertTrue((s_dir / "current.json").is_file())
            self.assertTrue(is_session_completed(s_dir))

            manifest, m_path, cap_id = load_session_manifest(s_dir)
            self.assertNotEqual(cap_id, "legacy")
            self.assertIn(manifest["schema_version"], ("3.0.0", "3.2.0"))
            self.assertEqual(manifest["capture_status"], "complete")
            self.assertEqual(manifest["visual_mode"], "v3_native_mp4")
            self.assertEqual(manifest["effective_speed"], 1.0)
            self.assertIsNone(manifest["layout_degraded"])
            self.assertTrue(manifest["audio_ok"])
            self.assertGreater(manifest["audio"]["max_rms"], 100.0)
            self.assertEqual(manifest["audio"]["source_role"], "teacher")

            # Native 1080p slide resolution preserved + red-pen annotation detected
            slides = manifest["slides"]
            self.assertEqual(len(slides), 2)
            with Image.open(m_path.parent / slides[0]["path"]) as im0:
                self.assertEqual(im0.size, (1920, 1080))
            self.assertTrue(slides[1]["has_annotations"])

            # Blackboard frame extracted + contact sheets built
            self.assertGreaterEqual(len(manifest["blackboard"]), 1)
            self.assertTrue((m_path.parent / manifest["blackboard"][0]["enhanced_path"]).is_file())
            self.assertGreaterEqual(len(manifest["sheets"]["ppt_sheets"]), 1)
            self.assertGreaterEqual(len(manifest["sheets"]["bb_sheets"]), 1)

            # No URL or host path leaked in source_media
            raw_manifest = m_path.read_text(encoding="utf-8")
            self.assertNotIn("http://", raw_manifest)
            self.assertNotIn("https://", raw_manifest)
            self.assertNotIn(str(self.ppt_mp4), raw_manifest)

            # Full v2.4 offline toolchain compatibility
            tl = build_timeline(manifest)
            self.assertGreaterEqual(tl["coverage"]["coverage_ratio"], 0.99)
            plan = build_read_plan(s_dir, out_dir=tmp / "plan", deep_audio=True)
            self.assertGreaterEqual(len(plan["windows"]), 1)
            audit_rep = audit_course(out_root / "TestCourse", tmp / "audit", deep_audio=True)
            self.assertEqual(audit_rep["status_counts"].get("complete"), 1)
        finally:
            _cleanup(tmp)

    def test_03_ingest_single_video(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v30_single_", dir=str(TEST_OUT_DIR)))
        try:
            out_root = tmp / "sessions"
            rc = cli_main(
                [
                    "ingest",
                    "--course",
                    "SingleCourse",
                    "--session",
                    "S02",
                    "--video",
                    str(self.teacher_mp4),
                    "--out-root",
                    str(out_root),
                    "--fps",
                    "0.5",
                    "--bb-fps",
                    "0.5",
                ]
            )
            self.assertEqual(rc, 0)
            s_dir = out_root / "SingleCourse" / "S02"
            manifest, _, _ = load_session_manifest(s_dir)
            self.assertEqual(manifest["layout_degraded"], "single_video_only")
            self.assertEqual(manifest["capture_status"], "complete")
            self.assertGreater(manifest["audio"]["max_rms"], 100.0)
        finally:
            _cleanup(tmp)

    def test_04_range_resumable_download_and_temp_cleanup(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v30_dl_", dir=str(TEST_OUT_DIR)))
        raw_bytes = os.urandom(256 * 1024)
        _RangeTruncateHandler.payload = raw_bytes
        _RangeTruncateHandler.hit_count = 0
        _RangeTruncateHandler.seen_ranges = []
        _RangeTruncateHandler.seen_cookies = []

        srv = _ReusableTCPServer(("127.0.0.1", 0), _RangeTruncateHandler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            dest = tmp / "resumed.mp4"
            res = download_media_file(
                f"http://127.0.0.1:{port}/video.mp4?token=secret123",
                dest,
                headers={"Cookie": "sid=supersecret"},
                max_retries=3,
                chunk_size=32 * 1024,
                label="test_stream",
            )
            self.assertEqual(res["file_bytes"], len(raw_bytes))
            self.assertEqual(dest.read_bytes(), raw_bytes)
            self.assertGreaterEqual(_RangeTruncateHandler.hit_count, 2)
            self.assertTrue(_RangeTruncateHandler.seen_ranges)
            self.assertIn("sid=supersecret", _RangeTruncateHandler.seen_cookies)
            self.assertFalse(dest.with_name(dest.name + ".part").exists())

            # Verify temp dir cleanup inside _fetch_single_session even on ingest failure
            from hdu_capture import _fetch_single_session
            from types import SimpleNamespace

            s_dir = tmp / "sess_cleanup"
            fake_args = SimpleNamespace(
                course="C",
                layout="单屏",
                channel="教师1",
                auto_config=False,
                fps=0.5,
                bb_fps=0.25,
                audio_source="auto",
                audio_bitrate="96k",
                trim_ppt_margins=False,
                no_blackboard=True,
                max_lecture_minutes=0.0,
                download_timeout=15.0,
                keep_videos=False,
                legacy_flat=False,
            )

            class _FakeCDP:
                def configure_hdu_player(self, **kwargs):
                    return {}

                def set_playback_state(self, playing):
                    return {"ok": True}

                def wait_for_videos(self, **kwargs):
                    return True

                def get_media_sources(self):
                    return {
                        "origin": f"http://127.0.0.1:{port}",
                        "userAgent": "TestUA",
                        "videos": [
                            {
                                "src": f"http://127.0.0.1:{port}/v.mp4",
                                "videoWidth": 1920,
                                "videoHeight": 1080,
                                "duration": 8.0,
                                "isBlob": False,
                                "isHls": False,
                            }
                        ],
                    }

                def get_cookie_header(self, urls):
                    return "sid=tok"

            with mock.patch("core.video_ingest.ingest_lecture_videos", side_effect=RuntimeError("boom")):
                out = _fetch_single_session(fake_args, _FakeCDP(), "S99", s_dir, "run_clean_test")
            self.assertEqual(out["exit_code"], 1)
            self.assertEqual(list(s_dir.glob(".tmp_fetch_*")), [])
            self.assertEqual(list(s_dir.rglob("*.mp4")), [])
        finally:
            srv.shutdown()
            srv.server_close()
            _cleanup(tmp)

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome")
    def test_05_fetch_mock_dual_mp4_cdp_e2e(self) -> None:
        from browser.cdp_bridge import find_free_port

        tmp = Path(tempfile.mkdtemp(prefix="v30_e2e_", dir=str(TEST_OUT_DIR)))
        web_dir = tmp / "web"
        web_dir.mkdir()
        shutil.copy2(self.ppt_mp4, web_dir / "ppt.mp4")
        shutil.copy2(self.teacher_mp4, web_dir / "teacher.mp4")
        (web_dir / "index.html").write_text(
            """<!doctype html>
<html><head><meta charset="utf-8"><title>Mock HDU Dual MP4</title></head>
<body>
  <video id="v-ppt" src="/ppt.mp4" preload="auto" muted playsinline width="640" height="360"></video>
  <video id="v-tea" src="/teacher.mp4" preload="auto" muted playsinline width="640" height="360"></video>
</body></html>
""",
            encoding="utf-8",
        )

        handler = functools.partial(_QuietStaticHandler, directory=str(web_dir))
        srv = _ReusableTCPServer(("127.0.0.1", 0), handler)
        web_port = srv.server_address[1]
        cdp_port = find_free_port()
        prof_dir = tmp / "profile"
        out_root = tmp / "sessions"
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            rc = cli_main(
                [
                    "fetch",
                    "--course",
                    "MockCourse",
                    "--session",
                    "S01",
                    "--current-page",
                    "--headless-url",
                    f"http://127.0.0.1:{web_port}/index.html",
                    "--port",
                    str(cdp_port),
                    "--profile-dir",
                    str(prof_dir),
                    "--out-root",
                    str(out_root),
                    "--no-auto-config",
                    "--fps",
                    "1.0",
                    "--bb-fps",
                    "1.0",
                ]
            )
            self.assertEqual(rc, 0)
            s_dir = out_root / "MockCourse" / "S01"
            self.assertTrue(is_session_completed(s_dir))

            # Temp dir & MP4s must be cleaned up automatically
            self.assertEqual(list(s_dir.glob(".tmp_fetch_*")), [])
            self.assertEqual(list(s_dir.rglob("*.mp4")), [])

            manifest, m_path, _ = load_session_manifest(s_dir)
            self.assertEqual(manifest["capture_backend"], "direct_mp4")
            self.assertEqual(manifest["visual_mode"], "v3_native_mp4")
            self.assertEqual(len(manifest["slides"]), 2)
            with Image.open(m_path.parent / manifest["slides"][0]["path"]) as im0:
                self.assertEqual(im0.size, (1920, 1080))
            raw_manifest = m_path.read_text(encoding="utf-8")
            self.assertNotIn("http://", raw_manifest)
            self.assertNotIn("Cookie", raw_manifest)
        finally:
            srv.shutdown()
            srv.server_close()
            _cleanup(tmp)

    def test_06_parallel_range_download_with_retry(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="v30_par_dl_", dir=str(TEST_OUT_DIR)))
        raw_bytes = os.urandom(320 * 1024)
        lock = threading.Lock()
        state = {"dropped_once": False, "range_hits": 0}

        class _ParHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                pass

            def do_HEAD(self) -> None:
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()

            def do_GET(self) -> None:
                rng = self.headers.get("Range")
                if not rng:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                m = re.match(r"bytes=(\d+)-(\d*)", rng.strip())
                if not m:
                    self.send_response(400)
                    self.end_headers()
                    return
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(raw_bytes) - 1
                end = min(end, len(raw_bytes) - 1)
                chunk = raw_bytes[start : end + 1]
                should_drop = False
                with lock:
                    state["range_hits"] += 1
                    if start > 0 and not state["dropped_once"]:
                        state["dropped_once"] = True
                        should_drop = True
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(raw_bytes)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                if should_drop:
                    self.wfile.write(chunk[: len(chunk) // 2])
                    self.wfile.flush()
                    self.connection.close()
                    return
                self.wfile.write(chunk)

        srv = _ReusableTCPServer(("127.0.0.1", 0), _ParHandler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            dest = tmp / "parallel.mp4"
            res = download_media_file(
                f"http://127.0.0.1:{port}/video.mp4",
                dest,
                connections=4,
                part_size=64 * 1024,
                max_retries=3,
                label="par_stream",
            )
            self.assertEqual(res["file_bytes"], len(raw_bytes))
            self.assertEqual(res["connections"], 4)
            self.assertEqual(dest.read_bytes(), raw_bytes)
            self.assertGreaterEqual(state["range_hits"], 6)
            self.assertTrue(state["dropped_once"])
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
        finally:
            srv.shutdown()
            srv.server_close()
            _cleanup(tmp)

    def _start_multipart_server(self, file_map: dict[str, bytes], *, allow_multipart: bool = True):
        class _MPHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                pass

            def do_HEAD(self) -> None:
                name = self.path.split("?", 1)[0].lstrip("/")
                data = file_map.get(name)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()

            def do_GET(self) -> None:
                name = self.path.split("?", 1)[0].lstrip("/")
                data = file_map.get(name)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                total = len(data)
                rng = self.headers.get("Range")
                if not rng or not rng.lower().startswith("bytes="):
                    self.send_response(200)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(total))
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                parts = [p.strip() for p in rng[6:].split(",") if p.strip()]
                parsed: list[tuple[int, int]] = []
                for p in parts:
                    m = re.match(r"(\d+)-(\d*)", p)
                    if not m:
                        continue
                    s = int(m.group(1))
                    e = int(m.group(2)) if m.group(2) else total - 1
                    e = min(e, total - 1)
                    if s <= e:
                        parsed.append((s, e))

                if len(parsed) == 1:
                    s, e = parsed[0]
                    chunk = data[s : e + 1]
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {s}-{e}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                if not allow_multipart:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                boundary = "TESTBOUNDARY123456"
                chunks: list[bytes] = []
                for s, e in parsed:
                    chunks.append(
                        f"--{boundary}\r\n"
                        f"Content-Type: video/mp4\r\n"
                        f"Content-Range: bytes {s}-{e}/{total}\r\n\r\n".encode("latin1")
                    )
                    chunks.append(data[s : e + 1])
                    chunks.append(b"\r\n")
                chunks.append(f"--{boundary}--\r\n".encode("latin1"))
                body = b"".join(chunks)
                self.send_response(206)
                self.send_header("Content-Type", f"multipart/byteranges; boundary={boundary}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _ReusableTCPServer(("127.0.0.1", 0), _MPHandler)
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        return srv

    def test_07_sparse_moov_parse_adts_and_annexb_decode(self) -> None:
        from core.mp4_sparse import (
            decode_annexb_keyframes,
            extract_sparse_audio_to_mp3,
            fetch_byte_ranges,
            fetch_mp4_moov,
            head_content_length,
            parse_moov_tracks,
        )

        tmp = Path(tempfile.mkdtemp(prefix="v31_moov_", dir=str(TEST_OUT_DIR)))
        ppt_bytes = self.ppt_mp4.read_bytes()
        tea_bytes = self.teacher_mp4.read_bytes()
        srv = self._start_multipart_server({"ppt.mp4": ppt_bytes, "teacher.mp4": tea_bytes})
        port = srv.server_address[1]
        try:
            u_ppt = f"http://127.0.0.1:{port}/ppt.mp4"
            u_tea = f"http://127.0.0.1:{port}/teacher.mp4"

            ppt_len = head_content_length(u_ppt, {})
            self.assertEqual(ppt_len, len(ppt_bytes))
            moov, _ = fetch_mp4_moov(u_ppt, {}, ppt_len)
            tracks = parse_moov_tracks(moov)
            self.assertIsNotNone(tracks["video"])
            self.assertIsNotNone(tracks["audio"])
            vt = tracks["video"]
            self.assertEqual((vt["width"], vt["height"]), (1920, 1080))
            self.assertGreaterEqual(len(vt["keyframes"]), 1)

            # Decode first & last keyframe via Annex-B
            kfs = [vt["keyframes"][0], vt["keyframes"][-1]]
            payloads, _ = fetch_byte_ranges(
                u_ppt, [(k["start"], k["end"]) for k in kfs], headers={}, batch_size=2, workers=2
            )
            imgs = decode_annexb_keyframes(payloads, vt["avcc"], vt["width"], vt["height"])
            self.assertEqual(len(imgs), len(kfs))
            self.assertEqual(imgs[0].size, (1920, 1080))

            # Extract audible AAC audio from teacher MP4 to MP3 via multi-range
            t_len = head_content_length(u_tea, {})
            t_moov, _ = fetch_mp4_moov(u_tea, {}, t_len)
            t_tracks = parse_moov_tracks(t_moov)
            out_mp3 = tmp / "audio.mp3"
            a_stats, _ = extract_sparse_audio_to_mp3(
                u_tea, t_tracks["audio"], out_mp3, headers={}, workers=2, batch_size=40
            )
            self.assertEqual(a_stats["ffmpeg_returncode"], 0)
            self.assertGreater(a_stats["max_rms"], 100.0)
            self.assertAlmostEqual(a_stats["audio_sec"], 8.0, delta=0.5)
            self.assertEqual(list(tmp.glob(".tmp_sparse_*.aac")), [])
        finally:
            srv.shutdown()
            srv.server_close()
            _cleanup(tmp)

    def test_08_sparse_dual_stream_e2e_savings_and_fallback(self) -> None:
        from types import SimpleNamespace
        from core.mp4_sparse import SparseUnsupportedError, ingest_sparse_streams
        from hdu_capture import _fetch_single_session

        tmp = Path(tempfile.mkdtemp(prefix="v31_sparse_e2e_", dir=str(TEST_OUT_DIR)))
        ppt_bytes = self.ppt_mp4.read_bytes()
        tea_bytes = self.teacher_mp4.read_bytes()
        srv_ok = self._start_multipart_server({"ppt.mp4": ppt_bytes, "teacher.mp4": tea_bytes}, allow_multipart=True)
        srv_no_mp = self._start_multipart_server({"ppt.mp4": ppt_bytes, "teacher.mp4": tea_bytes}, allow_multipart=False)
        try:
            u_ppt = f"http://127.0.0.1:{srv_ok.server_address[1]}/ppt.mp4"
            u_tea = f"http://127.0.0.1:{srv_ok.server_address[1]}/teacher.mp4"
            out_root = tmp / "sessions"
            s_dir = out_root / "SparseCourse" / "S01"

            manifest = ingest_sparse_streams(
                course="SparseCourse",
                session_name="S01",
                session_dir=s_dir,
                stream_urls=[u_tea, u_ppt],
                headers={"Cookie": "sid=secret_tok"},
                ppt_interval_s=1.0,
                max_bb_frames=20,
                workers=2,
            )
            self.assertEqual(manifest["capture_status"], "complete")
            self.assertEqual(manifest["capture_backend"], "sparse_mp4")
            self.assertEqual(manifest["visual_mode"], "v3_sparse_mp4")
            self.assertTrue(is_session_completed(s_dir))
            self.assertGreater(manifest["audio"]["max_rms"], 100.0)
            self.assertEqual(manifest["audio"]["source_role"], "teacher")

            loaded, m_path, _ = load_session_manifest(s_dir)
            with Image.open(m_path.parent / loaded["slides"][0]["path"]) as im0:
                self.assertEqual(im0.size, (1920, 1080))
            self.assertEqual(list(s_dir.rglob("*.mp4")), [])
            self.assertEqual(list(s_dir.rglob("*.aac")), [])
            raw_m = m_path.read_text(encoding="utf-8")
            self.assertNotIn("http://", raw_m)
            self.assertNotIn("secret_tok", raw_m)

            # v2.4 offline toolchain compatibility
            tl = build_timeline(loaded)
            self.assertGreaterEqual(tl["coverage"]["coverage_ratio"], 0.99)
            plan = build_read_plan(s_dir, out_dir=tmp / "plan", deep_audio=True)
            self.assertGreaterEqual(len(plan["windows"]), 1)
            rep = audit_course(out_root / "SparseCourse", tmp / "audit", deep_audio=True)
            self.assertEqual(rep["status_counts"].get("complete"), 1)

            # Fallback check: when server rejects multipart/byteranges, SparseUnsupportedError triggers smart/full download!
            u_ppt_fb = f"http://127.0.0.1:{srv_no_mp.server_address[1]}/ppt.mp4"
            u_tea_fb = f"http://127.0.0.1:{srv_no_mp.server_address[1]}/teacher.mp4"
            with self.assertRaises(SparseUnsupportedError):
                ingest_sparse_streams(
                    course="FB",
                    session_name="S02",
                    session_dir=tmp / "fb_direct",
                    stream_urls=[u_tea_fb, u_ppt_fb],
                    headers={},
                    workers=2,
                )

            class _FakeCDP:
                def wait_for_videos(self, **kwargs):
                    return True

                def set_playback_state(self, playing):
                    return {"ok": True}

                def get_media_sources(self):
                    return {
                        "origin": f"http://127.0.0.1:{srv_no_mp.server_address[1]}",
                        "userAgent": "TestUA",
                        "videos": [
                            {"src": u_ppt_fb, "videoWidth": 1920, "videoHeight": 1080, "duration": 8.0, "isBlob": False, "isHls": False},
                            {"src": u_tea_fb, "videoWidth": 1280, "videoHeight": 720, "duration": 8.0, "isBlob": False, "isHls": False},
                        ],
                    }

                def get_cookie_header(self, urls):
                    return ""

            fb_args = SimpleNamespace(
                course="FB",
                layout="双屏",
                channel="教师1",
                auto_config=False,
                stream_mode="sparse",
                download_workers=2,
                download_timeout=20.0,
                ppt_interval=1.0,
                max_bb_frames=10,
                fps=1.0,
                bb_fps=1.0,
                audio_source="auto",
                audio_bitrate="96k",
                trim_ppt_margins=False,
                no_blackboard=False,
                max_lecture_minutes=0.0,
                keep_videos=False,
                legacy_flat=False,
            )
            fb_dir = tmp / "fb_fallback"
            fb_manifest = _fetch_single_session(fb_args, _FakeCDP(), "S02", fb_dir, "run_fb_test")
            self.assertEqual(fb_manifest["exit_code"], 0)
            self.assertEqual(fb_manifest["capture_status"], "complete")
            self.assertEqual(list(fb_dir.rglob("*.mp4")), [])
        finally:
            srv_ok.shutdown()
            srv_ok.server_close()
            srv_no_mp.shutdown()
            srv_no_mp.server_close()
            _cleanup(tmp)

    def test_09_overlay_rejection_http_edges_and_legacy_promote(self) -> None:
        from core.capture_state import VersionedRunStore
        from core.mp4_sparse import (
            SparseUnsupportedError,
            _KeepAlivePool,
            _extract_requested_spans,
            _parse_multipart_segments,
            fetch_byte_ranges,
        )
        from vision.slide_dedup import SlideDeduplicator, analyze_frame_diff, to_canonical_rgb

        tmp = Path(tempfile.mkdtemp(prefix="v32_edges_", dir=str(TEST_OUT_DIR)))
        try:
            # 1) Floating gray menu overlay MUST NOT overwrite clean slide or set has_annotations=True
            clean = _make_ppt_frame(1, red_pen=False)
            with_menu = clean.copy()
            ImageDraw.Draw(with_menu).rectangle((1320, 260, 1780, 740), fill=(232, 232, 232), outline=(140, 140, 140), width=4)
            ImageDraw.Draw(with_menu).rectangle((1340, 310, 1760, 360), fill=(195, 198, 204))
            ImageDraw.Draw(with_menu).rectangle((1340, 390, 1760, 440), fill=(195, 198, 204))

            diff_menu = analyze_frame_diff(to_canonical_rgb(clean), to_canonical_rgb(with_menu))
            self.assertTrue(diff_menu["is_ui_overlay"])
            self.assertFalse(diff_menu["is_genuine_pen_ink"])

            dd = SlideDeduplicator(tmp / "slides_menu", ink_debounce_frames=1)
            dd.process_frame(clean, 0.0)
            dd.process_frame(clean, 6.0)
            ev = dd.process_frame(with_menu, 12.0)
            self.assertEqual(ev, "overlay_ignored")
            recs = dd.finalize()
            self.assertEqual(len(recs), 1)
            self.assertFalse(recs[0].has_annotations)
            self.assertGreaterEqual(recs[0].overlay_rejected, 1)

            # 2) Genuine red pen ink MUST be preserved with has_annotations=True
            clean2 = _make_ppt_frame(2, red_pen=False)
            inked2 = _make_ppt_frame(2, red_pen=True)
            dd2 = SlideDeduplicator(tmp / "slides_ink", ink_debounce_frames=1)
            dd2.process_frame(clean2, 0.0)
            dd2.process_frame(inked2, 4.0)
            recs2 = dd2.finalize()
            self.assertTrue(recs2[0].has_annotations)

            # 3) RFC 9110 merged & out-of-order multipart/byteranges slicing
            full = bytes(range(256))
            boundary = "BND99"
            mp_body = (
                f"--{boundary}\r\nContent-Range: bytes 20-39/256\r\n\r\n".encode("latin1")
                + full[20:40]
                + f"\r\n--{boundary}\r\nContent-Range: bytes 0-19/256\r\n\r\n".encode("latin1")
                + full[0:20]
                + f"\r\n--{boundary}--\r\n".encode("latin1")
            )
            segs = _parse_multipart_segments(mp_body, f"multipart/byteranges; boundary={boundary}")
            got_map, miss = _extract_requested_spans(segs, [(0, 9), (10, 19), (25, 34)])
            self.assertEqual(miss, [])
            self.assertEqual(got_map[(0, 9)], full[0:10])
            self.assertEqual(got_map[(10, 19)], full[10:20])
            self.assertEqual(got_map[(25, 34)], full[25:35])

            # 4) Conflicting overlapping segment MUST raise SparseUnsupportedError
            bad_segs = [(0, 10, b"A" * 11, 256), (5, 15, b"B" * 11, 256)]
            with self.assertRaises(SparseUnsupportedError):
                _extract_requested_spans(bad_segs, [(5, 8)])

            # 5) Missing-span-only retry verification via mock HTTP server
            data_blob = os.urandom(128)
            seen_ranges: list[str] = []

            class _PartialRetryHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args) -> None:
                    pass

                def do_GET(self) -> None:
                    rng = self.headers.get("Range", "")
                    seen_ranges.append(rng)
                    b = "RB"
                    if len(seen_ranges) == 1:
                        # Return only the first requested span, omitting the second!
                        body = (
                            f"--{b}\r\nContent-Range: bytes 0-15/128\r\n\r\n".encode("latin1")
                            + data_blob[0:16]
                            + f"\r\n--{b}--\r\n".encode("latin1")
                        )
                    else:
                        body = (
                            f"--{b}\r\nContent-Range: bytes 32-47/128\r\n\r\n".encode("latin1")
                            + data_blob[32:48]
                            + f"\r\n--{b}--\r\n".encode("latin1")
                        )
                    self.send_response(206)
                    self.send_header("Content-Type", f"multipart/byteranges; boundary={b}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv_r = _ReusableTCPServer(("127.0.0.1", 0), _PartialRetryHandler)
            tr = threading.Thread(target=srv_r.serve_forever, daemon=True)
            tr.start()
            try:
                out_p, _ = fetch_byte_ranges(
                    f"http://127.0.0.1:{srv_r.server_address[1]}/x.mp4",
                    [(0, 15), (32, 47)],
                    headers={},
                    batch_size=10,
                    workers=1,
                    max_retries=2,
                )
                self.assertEqual(out_p, [data_blob[0:16], data_blob[32:48]])
                # Retry MUST request ONLY the missing span (32-47), NOT re-fetch 0-15!
                self.assertEqual(len(seen_ranges), 2)
                self.assertEqual(seen_ranges[1], "bytes=32-47")
            finally:
                srv_r.shutdown()
                srv_r.server_close()

            # 6) Keep-Alive pool reuses 1 TCP socket across multiple requests
            conn_count = {"accepted": 0}
            blob_ka = os.urandom(4096)

            class _KeepAliveHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args) -> None:
                    pass

                def setup(self) -> None:
                    conn_count["accepted"] += 1
                    super().setup()

                def do_GET(self) -> None:
                    rng = self.headers.get("Range", "bytes=0-15")
                    m = re.match(r"bytes=(\d+)-(\d+)", rng)
                    s, e = int(m.group(1)), int(m.group(2))
                    chunk = blob_ka[s : e + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {s}-{e}/{len(blob_ka)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(chunk)

            srv_ka = _ReusableTCPServer(("127.0.0.1", 0), _KeepAliveHandler)
            t_ka = threading.Thread(target=srv_ka.serve_forever, daemon=True)
            t_ka.start()
            kp = _KeepAlivePool()
            try:
                u_ka = f"http://127.0.0.1:{srv_ka.server_address[1]}/ka.mp4"
                for off in (0, 64, 128, 256):
                    st, _, b, _ = kp.request_raw(
                        u_ka, "GET", {"Range": f"bytes={off}-{off + 31}"}, timeout=10.0, expected_max_bytes=64
                    )
                    self.assertEqual(st, 206)
                    self.assertEqual(b, blob_ka[off : off + 32])
                self.assertEqual(conn_count["accepted"], 1)
            finally:
                kp.close_all()
                srv_ka.shutdown()
                srv_ka.server_close()

            # 7) promote_run protects healthy legacy flat manifest against partial/failed overwrite
            leg_dir = tmp / "legacy_sess"
            leg_dir.mkdir()
            (leg_dir / "audio.mp3").write_bytes(b"\x00" * 20000)
            (leg_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "stop_reason": "video_ended",
                        "audio": {"out_mp3_path": "audio.mp3", "file_bytes": 20000, "audio_sec": 20.0, "max_rms": 900.0, "silence_alert": False},
                    }
                ),
                encoding="utf-8",
            )
            bad_r = VersionedRunStore.prepare_run_dir(leg_dir, "run_partial")
            (bad_r / "audio.mp3").write_bytes(b"\x00" * 20000)
            VersionedRunStore.atomic_write_json(bad_r / "manifest.json", {"stop_reason": "max_lecture_minutes_reached"})
            self.assertFalse(VersionedRunStore.promote_run(leg_dir, "run_partial", "partial"))
            self.assertFalse((leg_dir / "current.json").exists())
        finally:
            _cleanup(tmp)

    def test_10_uint8_safety_slide65_menu_and_desktop_chrome(self) -> None:
        import numpy as np
        from vision.slide_dedup import (
            CANONICAL_H,
            CANONICAL_W,
            SlideDeduplicator,
            analyze_frame_diff,
            classify_pair,
            compute_slide_metrics,
            is_desktop_or_editor_chrome,
            is_pillarboxed_slide,
            to_canonical_rgb,
        )

        tmp = Path(tempfile.mkdtemp(prefix="v32_s65_", dir=str(TEST_OUT_DIR)))
        try:
            # 1) uint8 canonical arrays MUST match float32 and never wrap around on tiny noise
            rng = np.random.default_rng(7)
            base_f = np.full((CANONICAL_H, CANONICAL_W, 3), 180.0, dtype=np.float32)
            base_f[60:240, 80:320] = 90.0
            noisy_f = np.clip(base_f + rng.integers(-1, 2, size=base_f.shape).astype(np.float32), 0.0, 255.0)
            m_f32 = compute_slide_metrics(base_f, noisy_f)
            m_u8 = compute_slide_metrics(base_f.astype(np.uint8), noisy_f.astype(np.uint8))
            self.assertAlmostEqual(m_u8["mad"], m_f32["mad"], delta=1e-3)
            self.assertAlmostEqual(m_u8["ssim_mean"], m_f32["ssim_mean"], delta=1e-3)
            self.assertEqual(classify_pair(m_u8), "same")

            # 2) Slide #65 exact-geometry regression:
            # Pillarboxed slide (luma=218) with dark text lines and gray footer (luma=175)
            def _make_s65_base() -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (30, 30, 30))
                d = ImageDraw.Draw(im)
                d.rectangle((240, 0, 1680, 1080), fill=(218, 218, 218))
                # Header & text lines
                for yy in (140, 240, 340, 440, 540, 640, 740):
                    d.rectangle((360, yy, 1480, yy + 24), fill=(45, 45, 50))
                # Footer band covering y=882..1080 (approx y=245..300 on 400x300)
                d.rectangle((240, 882, 1680, 990), fill=(175, 175, 175))
                d.rectangle((240, 990, 1680, 1080), fill=(203, 203, 203))
                d.rectangle((340, 910, 880, 955), fill=(70, 70, 70))
                return im

            clean65 = _make_s65_base()
            # Variant A: bottom-left WPS hover toolbar + white/light-gray popup menu covering text & footer
            menu_with_tb = clean65.copy()
            dt = ImageDraw.Draw(menu_with_tb)
            dt.rectangle((240, 995, 610, 1065), fill=(160, 162, 166), outline=(110, 110, 110), width=2)
            dt.rectangle((504, 692, 710, 996), fill=(216, 216, 216), outline=(165, 165, 165), width=2)
            for my in (720, 770, 820, 870, 920):
                dt.rectangle((525, my, 680, my + 10), fill=(155, 155, 155))

            # Variant B: right-click white popup menu without bottom toolbar
            menu_only = clean65.copy()
            dm = ImageDraw.Draw(menu_only)
            dm.rectangle((504, 692, 710, 996), fill=(216, 216, 216), outline=(165, 165, 165), width=2)
            for my in (720, 770, 820, 870, 920):
                dm.rectangle((525, my, 680, my + 10), fill=(155, 155, 155))

            # Variant C: progressive diagram reveal adding dark/colored shapes on blank area
            step_reveal = clean65.copy()
            dr = ImageDraw.Draw(step_reveal)
            dr.rectangle((1100, 780, 1460, 870), fill=(35, 95, 165))
            dr.line((1120, 825, 1440, 825), fill=(240, 240, 240), width=4)

            diff_a = analyze_frame_diff(to_canonical_rgb(clean65), to_canonical_rgb(menu_with_tb))
            diff_b = analyze_frame_diff(to_canonical_rgb(clean65), to_canonical_rgb(menu_only))
            self.assertTrue(diff_a["is_ui_overlay"], f"Expected overlay for menu+toolbar, got {diff_a}")
            self.assertFalse(diff_a["is_genuine_pen_ink"])
            self.assertTrue(diff_b["is_ui_overlay"], f"Expected overlay for white menu only, got {diff_b}")
            self.assertFalse(diff_b["is_genuine_pen_ink"])

            # Verify dedup preserves clean pixel-for-pixel region
            dd = SlideDeduplicator(tmp / "s65_dedup", ink_debounce_frames=1)
            dd.process_frame(clean65, 0.0)
            dd.process_frame(clean65, 6.0)
            self.assertEqual(dd.process_frame(menu_with_tb, 12.0), "overlay_ignored")
            self.assertEqual(dd.process_frame(menu_only, 18.0), "overlay_ignored")
            recs = dd.finalize()
            self.assertEqual(len(recs), 1)
            self.assertFalse(recs[0].has_annotations)
            self.assertGreaterEqual(recs[0].overlay_rejected, 2)
            saved_arr = np.asarray(Image.open(recs[0].path).convert("RGB"))
            clean_arr = np.asarray(clean65.convert("RGB"))
            self.assertEqual(float(np.abs(saved_arr[690:1070, 240:720].astype(np.float32) - clean_arr[690:1070, 240:720].astype(np.float32)).max()), 0.0)

            # Progressive diagram reveal MUST still be preserved (not rejected as overlay)
            diff_c = analyze_frame_diff(to_canonical_rgb(clean65), to_canonical_rgb(step_reveal))
            self.assertFalse(diff_c["is_ui_overlay"], f"Progressive diagram falsely flagged: {diff_c}")

            # 3) Transient desktop / WPS edit-mode chrome suppression
            def _make_slide(seed_y: int) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (30, 30, 30))
                d = ImageDraw.Draw(im)
                d.rectangle((240, 0, 1680, 1080), fill=(218, 218, 218))
                d.rectangle((380, seed_y, 1520, seed_y + 180), fill=(35, 70, 120))
                return im

            def _make_editor_frame(tag: int) -> Image.Image:
                im = Image.new("RGB", (1920, 1080), (192, 194, 198))
                d = ImageDraw.Draw(im)
                d.rectangle((100, 120, 1500, 960), fill=(220, 220, 220))
                d.rectangle((200 + tag * 40, 220, 900, 500), fill=(60, 80, 130))
                # Uniform dark-gray Windows taskbar across full width
                d.rectangle((0, 1035, 1920, 1080), fill=(65, 68, 74))
                return im

            s1, s2, s3 = _make_slide(120), _make_slide(420), _make_slide(720)
            self.assertTrue(is_pillarboxed_slide(to_canonical_rgb(s1)))
            self.assertTrue(is_desktop_or_editor_chrome(to_canonical_rgb(_make_editor_frame(0)), has_pillarbox_baseline=True))
            self.assertFalse(is_desktop_or_editor_chrome(to_canonical_rgb(_make_editor_frame(0)), has_pillarbox_baseline=False))

            # 3 transient editor frames MUST be suppressed
            dd_ch = SlideDeduplicator(tmp / "chrome_transient", ink_debounce_frames=1)
            dd_ch.process_frame(s1, 0.0)
            dd_ch.process_frame(s1, 6.0)
            dd_ch.process_frame(s2, 12.0)
            dd_ch.process_frame(s2, 18.0)
            dd_ch.process_frame(s3, 24.0)
            dd_ch.process_frame(s3, 30.0)
            # Trigger flush of s3? No, s3 is active (pillarbox_slides_seen == 2 after s2 flushed!)
            for k in range(3):
                self.assertEqual(dd_ch.process_frame(_make_editor_frame(k), 36.0 + k * 6.0), "ui_chrome_ignored")
            s4 = _make_slide(260)
            dd_ch.process_frame(s4, 54.0)
            dd_ch.process_frame(s4, 60.0)
            recs_ch = dd_ch.finalize()
            self.assertEqual(len(recs_ch), 4)

            # 5 consecutive editor frames MUST be replayed and kept
            dd_ch2 = SlideDeduplicator(tmp / "chrome_persist", ink_debounce_frames=1)
            dd_ch2.process_frame(s1, 0.0)
            dd_ch2.process_frame(s1, 6.0)
            dd_ch2.process_frame(s2, 12.0)
            dd_ch2.process_frame(s2, 18.0)
            dd_ch2.process_frame(s3, 24.0)
            dd_ch2.process_frame(s3, 30.0)
            for k in range(5):
                dd_ch2.process_frame(_make_editor_frame(0), 36.0 + k * 6.0)
            recs_ch2 = dd_ch2.finalize()
            self.assertEqual(len(recs_ch2), 4)  # s1, s2, s3, editor
        finally:
            _cleanup(tmp)


if __name__ == "__main__":
    unittest.main()
