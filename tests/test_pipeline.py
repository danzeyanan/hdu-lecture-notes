"""Automated verification suite for HDU Smart Classroom lecture capture pipeline.

Tests:
1. Dual-Gate slide deduplication on the 5 real HDU screenshots + synthetic 24x20 red
   circle + 1.5x DPI resolution-invariance check.
2. Blackboard ROI cropping, pure-PIL/NumPy chalk enhancement, and 3x2 contact sheet build.
3. Full end-to-end occluded Chrome test: local HTTP dual-video SPA (`#jkp-1` PPT w/ 440Hz
   tone + `#jkp-2` blackboard) behind a topmost Win32 cover window, verifying silent
   virtual-sink audio routing (max_volume > -25 dB), `visual_mode == 'v2_ok'`,
   `sync_points`, slide extraction, and `ppt_sheet_01.png`. Zero stray processes left.
"""

from __future__ import annotations

import ctypes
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
import time
import unittest
import warnings
from ctypes import wintypes
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw, ImageFont

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from audio import loopback_recorder
from browser.cdp_bridge import (
    CDPClient,
    _find_profile_browser_procs,
    close_cdp_browser,
    create_browser_window_target,
    find_free_port,
    find_page_target,
    launch_hdu_browser,
)
from hdu_capture import _is_session_completed, parse_session_list
from hdu_capture import main as cli_main
from vision.blackboard import (
    BlackboardTracker,
    _detect_camera_pan,
    crop_blackboard_roi,
    detect_blackboard_bbox,
    enhance_blackboard_crop,
    is_chalkboard_frame,
)
from vision.contact_sheet import build_contact_sheets
from vision.slide_dedup import (
    SlideDeduplicator,
    classify_pair,
    compute_slide_metrics,
    trim_ppt_margins,
)
from vision.win32_capture import find_browser_hwnd

# Optional path to real HDU screenshots for local regression testing (not included in repo).
_REAL_SHOTS_ENV = os.environ.get("HDU_REAL_SHOTS_DIR", "").strip()
REAL_SHOTS_DIR = Path(_REAL_SHOTS_ENV) if _REAL_SHOTS_ENV else None
# Empirically measured full PPT pane in the 1024x969 HDU player screenshots
ENLARGED_PPT_BOX = (94, 367, 497, 669)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_OUT_DIR = PROJECT_ROOT / "tests" / "_artifacts"
_IS_CI = os.environ.get("CI", "").lower() in ("1", "true", "yes") or sys.platform != "win32"
_KEEP_ARTIFACTS = os.environ.get("HDU_KEEP_TEST_ARTIFACTS", "").strip() == "1"
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _cleanup_path(path: Path) -> None:
    if not _KEEP_ARTIFACTS and path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _make_synthetic_slide(title: str, lines: list[str], seed: int = 0) -> Image.Image:
    im = Image.new("RGB", (800, 600), (246, 248, 251))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 800, 74], fill=(24, 58, 118))
    try:
        f_title = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 30)
        f_body = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 26)
    except Exception:
        f_title = ImageFont.load_default()
        f_body = ImageFont.load_default()
    d.text((28, 20), title, fill=(255, 255, 255), font=f_title)
    for i, ln in enumerate(lines):
        d.text((40, 120 + i * 68), ln, fill=(22, 24, 30), font=f_body)
    if seed:
        rng = np.random.default_rng(seed)
        arr = np.asarray(im, dtype=np.int16)
        noise = rng.integers(-2, 3, size=arr.shape, dtype=np.int16)
        im = Image.fromarray(np.clip(arr + noise, 0, 255).astype(np.uint8), mode="RGB")
    return im


def _make_synthetic_chalkboard_cam() -> Image.Image:
    im = Image.new("RGB", (640, 360), (26, 56, 40))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 220, 360], fill=(176, 180, 186))
    try:
        f = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 24)
    except Exception:
        f = ImageFont.load_default()
    # Low-contrast chalk strokes simulating classroom camera capture
    d.text((275, 85), "u_tt - a^2 u_xx = 0", fill=(108, 134, 118), font=f)
    d.text((275, 145), "p^2 U - a^2 U_xx = 0", fill=(112, 138, 122), font=f)
    d.text((275, 205), "U(x,p) = C1 e^{-(p/a)x}", fill=(105, 132, 115), font=f)
    return im


def _load_real_ppt(name: str) -> Image.Image:
    if REAL_SHOTS_DIR and (REAL_SHOTS_DIR / name).is_file():
        im = Image.open(REAL_SHOTS_DIR / name).convert("RGB")
        box = trim_ppt_margins(ENLARGED_PPT_BOX)
        return im.crop(box)
    if name == "final_step_46.png":
        return _make_synthetic_slide(
            "Slide A: Cauchy-Riemann Conditions",
            ["du/dx =  dv/dy", "du/dy = -dv/dx", "f'(z) = u_x + i v_x"],
        )
    seed_map = {"final_step_75.png": 0, "final_step_83.png": 11, "final_step_89.png": 29}
    return _make_synthetic_slide(
        "Slide B: Laplace Transform for PDE",
        ["L[u_tt] = p^2 U(x,p) - p u(x,0) - u_t(x,0)", "p^2 U - a^2 U_xx = 0  (x > 0)", "U(x,p) = C1 exp(-(p/a) x)"],
        seed=seed_map.get(name, 0),
    )


def _add_red_circle(im: Image.Image, center: tuple[int, int] = (240, 140), size: tuple[int, int] = (24, 20)) -> Image.Image:
    out = im.copy()
    draw = ImageDraw.Draw(out)
    rx, ry = size[0] // 2, size[1] // 2
    cx, cy = center
    draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], outline=(230, 20, 20), width=3)
    return out


class _CoverWindow:
    """Topmost opaque Win32 window to truly occlude the test Chrome window."""

    def __init__(self, rect: tuple[int, int, int, int]):
        self.rect = rect
        self.hwnd: int | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def close(self) -> None:
        self._stop.set()
        if self.hwnd:
            ctypes.windll.user32.PostMessageW(self.hwnd, 0x0010, 0, 0)
        self._thread.join(timeout=3.0)

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        left, top, right, bottom = self.rect
        x, y = max(0, left - 30), max(0, top - 30)
        w, h = (right - left) + 60, (bottom - top) + 60
        hwnd = user32.CreateWindowExW(
            0x00000008 | 0x08000000 | 0x00000080,  # TOPMOST | NOACTIVATE | TOOLWINDOW
            "Static",
            "TEST_OCCLUSION_COVER",
            0x80000000 | 0x10000000 | 0x00000005,  # POPUP | VISIBLE | SS_GRAYRECT
            x, y, w, h,
            None, None, None, None,
        )
        self.hwnd = int(hwnd)
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), x, y, w, h, 0x0010 | 0x0040)
        self._ready.set()
        msg = wintypes.MSG()
        while not self._stop.is_set():
            if user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                if msg.message == 0x0010:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            else:
                time.sleep(0.02)
        if hwnd:
            user32.DestroyWindow(hwnd)


def _kill_process_tree(pid: int, popen_obj: subprocess.Popen | None = None) -> None:
    try:
        import psutil

        p = psutil.Process(pid)
        for ch in p.children(recursive=True):
            ch.terminate()
        p.terminate()
        psutil.wait_procs([p], timeout=3.0)
        for ch in p.children(recursive=True):
            ch.kill()
        p.kill()
    except Exception:
        pass
    if popen_obj is not None:
        try:
            popen_obj.wait(timeout=3.0)
        except Exception:
            pass


def _generate_test_mp4s(work_dir: Path) -> tuple[Path, Path]:
    """Generate a 6s PPT MP4 (2 distinct bright slides + 440Hz tone) and a 6s blackboard MP4."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    ppt_mp4 = work_dir / "ppt_sim.mp4"
    bb_mp4 = work_dir / "bb_sim.mp4"
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 44)
    except Exception:
        font = ImageFont.load_default()

    # Create 2 static slide frames for 0-3s and 3-6s
    s1 = Image.new("RGB", (800, 600), (245, 247, 250))
    d1 = ImageDraw.Draw(s1)
    d1.rectangle([0, 0, 800, 80], fill=(25, 60, 120))
    d1.text((30, 18), "01. 复变函数与解析性", fill=(255, 255, 255), font=font)
    d1.text((40, 180), "du/dx = dv/dy,  du/dy = -dv/dx", fill=(15, 15, 15), font=font)
    s1_path = work_dir / "s1.png"
    s1.save(s1_path)

    s2 = Image.new("RGB", (800, 600), (250, 248, 242))
    d2 = ImageDraw.Draw(s2)
    d2.rectangle([0, 0, 800, 80], fill=(120, 40, 40))
    d2.text((30, 18), "02. 积分变换法求 PDE", fill=(255, 255, 255), font=font)
    d2.text((40, 180), "u_tt - a^2 u_xx = 0  (x>0, t>0)", fill=(15, 15, 15), font=font)
    d2.ellipse([300, 310, 480, 400], outline=(220, 20, 20), width=6)
    s2_path = work_dir / "s2.png"
    s2.save(s2_path)

    # Concat slideshow with 440Hz audio
    concat_txt = work_dir / "slides.txt"
    concat_txt.write_text(
        f"file '{s1_path.as_posix()}'\nduration 3.0\n"
        f"file '{s2_path.as_posix()}'\nduration 3.0\n"
        f"file '{s2_path.as_posix()}'\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-vf", "fps=15,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac", "-b:a", "96k",
            "-t", "6",
            "-movflags", "+faststart",
            str(ppt_mp4),
        ],
        check=True,
    )

    # Simulated dark green classroom camera with chalk text on right half
    bb = Image.new("RGB", (640, 360), (24, 52, 38))
    db = ImageDraw.Draw(bb)
    db.rectangle([0, 0, 250, 360], fill=(170, 175, 180))  # left screen
    db.text((285, 60), "L[u_tt] = s^2 U(x,s)", fill=(235, 240, 232), font=ImageFont.load_default())
    try:
        bf = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 28)
        db.text((280, 90), "a^2 U_xx - s^2 U = 0", fill=(235, 242, 235), font=bf)
        db.text((280, 160), "U(x,s) = C e^{-(s/a)x}", fill=(230, 238, 210), font=bf)
    except Exception:
        pass
    bb_path = work_dir / "bb_frame.png"
    bb.save(bb_path)
    subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(bb_path),
            "-t", "6",
            "-vf", "fps=10,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-movflags", "+faststart",
            str(bb_mp4),
        ],
        check=True,
    )
    return ppt_mp4, bb_mp4


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        TEST_OUT_DIR.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        _cleanup_path(TEST_OUT_DIR)

    def test_01_slide_dedup_real_hdu_screenshots(self) -> None:
        s46 = _load_real_ppt("final_step_46.png")
        s75 = _load_real_ppt("final_step_75.png")
        s83 = _load_real_ppt("final_step_83.png")
        s89 = _load_real_ppt("final_step_89.png")
        s75_red = _add_red_circle(s75, center=(220, 150), size=(24, 20))

        # Same-slide pairs -> 0 false positives
        for name, a, b in [("75v83", s75, s83), ("83v89", s83, s89), ("75v89", s75, s89)]:
            m = compute_slide_metrics(a, b)
            verdict = classify_pair(m)
            self.assertEqual(verdict, "same", f"{name} misclassified as {verdict}: {m}")

        # Different-slide pair -> flip
        m_diff = compute_slide_metrics(s46, s75)
        self.assertEqual(classify_pair(m_diff), "flip", f"46v75 metrics={m_diff}")

        # Small 24x20 red circle -> ink_update
        m_red = compute_slide_metrics(s75, s75_red)
        self.assertEqual(classify_pair(m_red), "ink_update", f"75v75_red metrics={m_red}")

        # Resolution invariance (1.5x scale)
        scale = 1.5

        def up(im: Image.Image) -> Image.Image:
            return im.resize((int(im.width * scale), int(im.height * scale)), Image.Resampling.BICUBIC)

        self.assertEqual(classify_pair(compute_slide_metrics(up(s75), up(s83))), "same")
        self.assertEqual(classify_pair(compute_slide_metrics(up(s46), up(s75))), "flip")
        self.assertEqual(classify_pair(compute_slide_metrics(up(s75), up(s75_red))), "ink_update")

        # Online deduplicator folds red-pen cluster into 1 final annotated slide
        dedup_dir = TEST_OUT_DIR / "dedup_slides"
        shutil.rmtree(dedup_dir, ignore_errors=True)
        dd = SlideDeduplicator(dedup_dir, ink_debounce_frames=2)
        self.assertEqual(dd.process_frame(s46, 10.0), "init")
        self.assertEqual(dd.process_frame(s75, 345.0), "flip")
        self.assertEqual(dd.process_frame(s83, 369.0), "same")
        self.assertEqual(dd.process_frame(s75_red, 375.0), "ink_pending")
        self.assertEqual(dd.process_frame(s75_red, 377.0), "ink_update")
        self.assertEqual(dd.process_frame(s75_red, 380.0), "same")
        recs = dd.finalize()
        self.assertEqual(len(recs), 2)
        self.assertFalse(recs[0].has_annotations)
        self.assertTrue(recs[1].has_annotations)
        print(f"[PASS] Test 1 metrics: diff={m_diff}, red={m_red}, clusters={len(recs)}")

    def test_02_blackboard_enhancement_and_contact_sheet(self) -> None:
        if REAL_SHOTS_DIR and (REAL_SHOTS_DIR / "final_step_30.png").is_file() and (REAL_SHOTS_DIR / "final_step_75.png").is_file():
            s30_full = Image.open(REAL_SHOTS_DIR / "final_step_30.png").convert("RGB")
            s75_full = Image.open(REAL_SHOTS_DIR / "final_step_75.png").convert("RGB")
            cam30 = s30_full.crop((26, 95, 558, 368))
            cam75 = s75_full.crop((102, 95, 520, 355))
            s30_pip = s30_full.crop((194, 103, 500, 324))
        else:
            cam30 = _make_synthetic_chalkboard_cam()
            cam75 = _make_synthetic_chalkboard_cam()
            s30_pip = _make_synthetic_slide("Slide 0: Course Intro", ["Boundary Value Problems", "Integral Transforms"])

        bb30 = crop_blackboard_roi(cam30)
        bb75 = crop_blackboard_roi(cam75)
        enh30 = enhance_blackboard_crop(bb30)
        enh75 = enhance_blackboard_crop(bb75)

        bb_out = TEST_OUT_DIR / "bb_sample"
        bb_out.mkdir(parents=True, exist_ok=True)
        bb30.save(bb_out / "bb30_raw.png")
        enh30.save(bb_out / "bb30_enhanced.png")
        bb75.save(bb_out / "bb75_raw.png")
        enh75.save(bb_out / "bb75_enhanced.png")

        # Measure local edge/stroke sharpness at matched scale (raw resized to enhanced size)
        raw_match = np.asarray(bb75.resize(enh75.size, Image.Resampling.BICUBIC).convert("L"), dtype=np.float32)
        enh_arr = np.asarray(enh75.convert("L"), dtype=np.float32)
        raw_grad = float(np.abs(np.diff(raw_match, axis=1)).mean() + np.abs(np.diff(raw_match, axis=0)).mean())
        enh_grad = float(np.abs(np.diff(enh_arr, axis=1)).mean() + np.abs(np.diff(enh_arr, axis=0)).mean())
        self.assertGreater(enh_grad, raw_grad * 1.15, f"Expected sharper chalk strokes: raw_grad={raw_grad:.2f}, enh_grad={enh_grad:.2f}")
        raw_std, enh_std = raw_grad, enh_grad

        # Build a 3x2 contact sheet from PPT slides
        s46 = _load_real_ppt("final_step_46.png")
        s75 = _load_real_ppt("final_step_75.png")
        s83 = _load_real_ppt("final_step_83.png")
        s89 = _load_real_ppt("final_step_89.png")
        s75_red = _add_red_circle(s75, center=(220, 150), size=(24, 20))

        items = []
        sheet_src = TEST_OUT_DIR / "sheet_src"
        sheet_src.mkdir(parents=True, exist_ok=True)
        for idx, (im, lbl) in enumerate([
            (s30_pip, "#01 | 00:10-02:30 | PPT"),
            (s46, "#02 | 02:30-08:10 | PPT"),
            (s75, "#03 | 05:45-06:09 | PPT"),
            (s83, "#04 | 06:09-06:35 | PPT"),
            (s89, "#05 | 06:35-07:00 | PPT"),
            (s75_red, "#06 | 07:00-08:00 | 红笔"),
        ], start=1):
            p = sheet_src / f"t_{idx}.png"
            im.save(p)
            items.append({"path": str(p), "label": lbl})

        sheets = build_contact_sheets(items, TEST_OUT_DIR / "sheets", prefix="ppt_sheet", cols=3, rows=2)
        self.assertEqual(len(sheets), 1)
        with Image.open(sheets[0]) as sh:
            self.assertGreaterEqual(sh.width, 1200)
            self.assertGreaterEqual(sh.height, 600)
        print(f"[PASS] Test 2: bb contrast {raw_std:.1f} -> {enh_std:.1f}, sheet={sheets[0]} ({sh.size})")

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome + virtual audio loopback sinks")
    def test_03_end_to_end_occluded_cdp_virtual_loopback(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="hdu_e2e_", dir=str(TEST_OUT_DIR)))
        prof_dir = tmp_dir / "profile"
        sess_dir = tmp_dir / "session"
        ppt_mp4, bb_mp4 = _generate_test_mp4s(tmp_dir)
        ppt_bytes = ppt_mp4.read_bytes()
        bb_bytes = bb_mp4.read_bytes()

        html = """<!doctype html><html><head><meta charset="utf-8"><title>HDU_E2E_SIM</title>
<style>
  body { margin: 0; background: #141923; display: flex; gap: 16px; padding: 20px; align-items: flex-start; }
  #jkp-1 { width: 640px; height: 480px; background: #000; }
  #jkp-2 { width: 480px; height: 270px; background: #000; }
</style></head><body>
  <video id="jkp-1" src="/ppt.mp4" playsinline></video>
  <video id="jkp-2" src="/bb.mp4" muted playsinline></video>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == "/ppt.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(ppt_bytes)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(ppt_bytes)
                elif self.path == "/bb.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(bb_bytes)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(bb_bytes)
                else:
                    b = html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()

        proc = launch_hdu_browser(
            url=f"http://127.0.0.1:{http_port}/",
            browser="chrome",
            port=cdp_port,
            profile_dir=prof_dir,
            window_size=(1280, 720),
            window_pos=(100, 100),
            extra_origins=[f"http://127.0.0.1:{http_port},*"],
        )
        cover = None
        try:
            # Wait for browser window
            hwnd = None
            for _ in range(40):
                hwnd = find_browser_hwnd(root_pid=proc.pid, title_substr="HDU_E2E_SIM")
                if hwnd:
                    break
                time.sleep(0.25)
            self.assertIsNotNone(hwnd, "Test Chrome window did not appear")

            # Place opaque cover window on top so Chrome is truly OCCLUDED (not minimized!)
            rc = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc))
            cover = _CoverWindow((rc.left, rc.top, rc.right, rc.bottom))
            cover.start()
            time.sleep(0.8)

            stop_flag = tmp_dir / "stop.flag"
            stop_timer = threading.Timer(7.5, lambda: stop_flag.write_text("stop", encoding="utf-8"))
            stop_timer.start()
            try:
                rc_code = cli_main([
                    "record",
                    "--course", "e2e_test",
                    "--session", "sim01",
                    "--session-dir", str(sess_dir),
                    "--port", str(cdp_port),
                    "--url-match", f"127.0.0.1:{http_port}",
                    "--title-match", "HDU_E2E_SIM",
                    "--browser-pid", str(proc.pid),
                    "--speed", "1.0",
                    "--fps", "1.0",
                    "--max-minutes", "0.25",
                    "--auto-play",
                    "--stop-file", str(stop_flag),
                ])
            finally:
                stop_timer.cancel()

            self.assertEqual(rc_code, 0)
            from core.timeline import load_session_manifest
            manifest, manifest_path, _ = load_session_manifest(sess_dir)
            self.assertTrue(manifest_path.is_file())

            audio_mp3 = manifest_path.parent / "audio.mp3"
            self.assertTrue(audio_mp3.is_file())
            self.assertGreater(audio_mp3.stat().st_size, 10000)

            # Verify captured virtual-sink audio loudness via ffmpeg volumedetect
            vd = subprocess.run(
                [shutil.which("ffmpeg"), "-i", str(audio_mp3), "-af", "volumedetect", "-f", "null", "-"],
                capture_output=True, text=True,
            )
            m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vd.stderr)
            self.assertIsNotNone(m, f"volumedetect failed: {vd.stderr}")
            max_db = float(m.group(1))
            self.assertGreater(max_db, -25.0, f"Expected audible virtual-sink capture, got max_volume={max_db} dB")

            self.assertEqual(manifest["visual_mode"], "v2_ok", f"fallback_reason={manifest.get('fallback_reason')}")
            self.assertGreaterEqual(len(manifest["sync_points"]), 1)
            self.assertGreaterEqual(len(manifest["slides"]), 1)
            self.assertTrue(manifest["sheets"]["ppt_sheets"])
            self.assertTrue((manifest_path.parent / manifest["sheets"]["ppt_sheets"][0]).is_file())
            print(
                f"[PASS] Test 3 E2E: sink={manifest['audio']['sink_label']}, "
                f"max_vol={max_db:.1f} dB, visual={manifest['visual_mode']}, "
                f"slides={len(manifest['slides'])}, bb={len(manifest['blackboard'])}, "
                f"sync_pts={len(manifest['sync_points'])}, "
                f"sheet={manifest['sheets']['ppt_sheets'][0]}"
            )
        finally:
            if cover:
                cover.close()
            _kill_process_tree(proc.pid, proc)
            httpd.shutdown()
            httpd.server_close()
            _cleanup_path(tmp_dir)

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome + virtual audio loopback sinks")
    def test_04_headless_cdp_virtual_loopback_and_player_ui(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="hdu_headless_", dir=str(TEST_OUT_DIR)))
        prof_dir = tmp_dir / "profile"
        sess_dir = tmp_dir / "session"
        ppt_mp4, bb_mp4 = _generate_test_mp4s(tmp_dir)
        ppt_bytes = ppt_mp4.read_bytes()
        bb_bytes = bb_mp4.read_bytes()

        # Mock HDU Vue player controls starting in wrong defaults:
        # 单屏, float-icon, 流畅模式 开启, 声道 PPT, 倍速 1X, paused
        html = """<!doctype html><html><head><meta charset="utf-8"><title>HDU_HEADLESS_MOCK</title>
<style>
  body { margin: 0; background: #141923; color: #fff; font-family: sans-serif; }
  .stage { display: flex; gap: 12px; padding: 12px; }
  #jkp-1 { width: 640px; height: 480px; background: #000; }
  #jkp-2 { width: 480px; height: 270px; background: #000; }
  .control-popper { display: none; }
</style></head><body>
  <div class="stage">
    <video id="jkp-1" src="/ppt.mp4" playsinline></video>
    <video id="jkp-2" src="/bb.mp4" muted playsinline></video>
  </div>
  <div class="control-btn play-btn"></div>
  <div class="video-layout-panel">
    <div class="video-layout-row">
      <div class="video-layout-row__label">屏幕数量</div>
      <div class="video-layout-segment">
        <button class="video-layout-segment__item active">单屏</button>
        <button class="video-layout-segment__item">双屏</button>
      </div>
    </div>
    <div class="video-layout-row">
      <div class="video-layout-row__label">布局模式</div>
      <div class="video-layout-segment video-layout-segment--icon">
        <button class="video-layout-segment__item video-layout-segment__item--icon active"><svg><use xlink:href="#icon-float-icon"></use></svg></button>
        <button class="video-layout-segment__item video-layout-segment__item--icon"><svg><use xlink:href="#icon-double-screen"></use></svg></button>
        <button class="video-layout-segment__item video-layout-segment__item--icon"><svg><use xlink:href="#icon-split-icon"></use></svg></button>
      </div>
    </div>
    <div class="video-layout-row">
      <div class="video-layout-row__label">流畅模式</div>
      <div class="video-layout-segment">
        <button class="video-layout-segment__item">关闭</button>
        <button class="video-layout-segment__item active">开启</button>
      </div>
    </div>
  </div>
  <div class="control-popper">
    <div class="popper-content"><ul class="popper-ul">
      <li>2X</li><li>1.5X</li><li>1.25X</li><li class="active">1X</li><li>0.75X</li><li>0.5X</li>
    </ul></div>
    <span class="popper-text">倍速</span>
  </div>
  <div class="control-popper">
    <div class="popper-content"><ul class="popper-ul">
      <li>教师1</li><li class="active">PPT</li>
    </ul></div>
    <span class="popper-text">声道</span>
  </div>
  <script>
    document.querySelectorAll('.video-layout-segment').forEach(seg => {
      seg.querySelectorAll('button').forEach(btn => {
        btn.addEventListener('click', () => {
          seg.querySelectorAll('button').forEach(b => b.classList.remove('active'));
          btn.classList.add('active');
        });
      });
    });
    document.querySelectorAll('.control-popper').forEach(pop => {
      const kind = pop.querySelector('.popper-text').textContent.trim();
      pop.querySelectorAll('li').forEach(li => {
        li.addEventListener('click', () => {
          pop.querySelectorAll('li').forEach(x => x.classList.remove('active'));
          li.classList.add('active');
          if (kind === '倍速') {
            const rate = parseFloat(li.textContent.replace('X', '')) || 1;
            document.querySelectorAll('video').forEach(v => { v.playbackRate = rate; });
          }
        });
      });
    });
    document.querySelector('.play-btn').addEventListener('click', () => {
      const vids = Array.from(document.querySelectorAll('video'));
      const paused = vids[0].paused;
      vids.forEach(v => paused ? v.play().catch(()=>{}) : v.pause());
    });
  </script>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == "/ppt.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(ppt_bytes)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(ppt_bytes)
                elif self.path == "/bb.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(bb_bytes)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(bb_bytes)
                else:
                    b = html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()
        try:
            rc_code = cli_main([
                "record",
                "--course", "headless_test",
                "--session", "S01",
                "--session-dir", str(sess_dir),
                "--port", str(cdp_port),
                "--profile-dir", str(prof_dir),
                "--headless-url", f"http://127.0.0.1:{http_port}/",
                "--extra-origin", f"http://127.0.0.1:{http_port},*",
                "--width", "1280",
                "--height", "720",
                "--speed", "2.0",
                "--fps", "1.0",
                "--max-minutes", "0.2",
            ])
            self.assertEqual(rc_code, 0)
            from core.timeline import load_session_manifest
            manifest, manifest_path, _ = load_session_manifest(sess_dir)
            self.assertEqual(manifest["capture_backend"], "cdp")
            self.assertEqual(manifest["visual_mode"], "v2_ok", f"fallback={manifest.get('fallback_reason')}")

            pc = manifest.get("player_config", {})
            self.assertTrue(pc.get("hduUiDetected"), f"player_config={pc}")
            self.assertTrue(pc.get("layoutClicked"), f"player_config={pc}")
            self.assertTrue(pc.get("splitClicked"), f"player_config={pc}")
            self.assertTrue(pc.get("fluentDisabled"), f"player_config={pc}")
            self.assertTrue(pc.get("channelClicked"), f"player_config={pc}")
            self.assertTrue(pc.get("speedClicked"), f"player_config={pc}")
            self.assertGreaterEqual(manifest.get("effective_speed", 0.0), 1.9)

            audio_mp3 = manifest_path.parent / "audio.mp3"
            vd = subprocess.run(
                [shutil.which("ffmpeg"), "-i", str(audio_mp3), "-af", "volumedetect", "-f", "null", "-"],
                capture_output=True, text=True,
            )
            m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vd.stderr)
            self.assertIsNotNone(m, f"volumedetect failed: {vd.stderr}")
            max_db = float(m.group(1))
            self.assertGreater(max_db, -25.0, f"Headless virtual-sink audio too quiet: {max_db} dB")

            # Verify no stray Chrome processes remain bound to test profile dir
            stray = _find_profile_browser_procs(prof_dir)
            self.assertEqual(len(stray), 0, f"Stray test Chrome procs left: {[p.pid for p in stray]}")
            print(
                f"[PASS] Test 4 Headless CDP: eff_speed={manifest['effective_speed']}x, "
                f"max_vol={max_db:.1f} dB, slides={len(manifest['slides'])}, "
                f"stop={manifest['stop_reason']}, stray=0"
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
            _cleanup_path(tmp_dir)

    def test_05_blackboard_adaptive_roi_and_temporal_median_erases_lecturer(self) -> None:
        w, h = 640, 360
        gt = Image.new("RGB", (w, h), (185, 188, 192))  # grey classroom wall / bottom margin
        d = ImageDraw.Draw(gt)
        d.rectangle([0, 0, 210, 295], fill=(235, 238, 242))  # bright projection screen on left
        d.rectangle([220, 20, 620, 295], fill=(24, 58, 42))  # dark-green chalkboard
        try:
            f = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 26)
        except Exception:
            f = ImageFont.load_default()
        d.text((240, 75), "L[u_tt] = p^2 U(x,p)", fill=(238, 242, 235), font=f)
        d.text((240, 155), "p^2 U - a^2 U_xx = 0", fill=(238, 242, 235), font=f)
        d.text((240, 225), "U(x,p) = C1 e^{-(p/a)x}", fill=(235, 240, 215), font=f)

        bbox = detect_blackboard_bbox(gt)
        # Must exclude left projection screen (x <= 210) and bottom wall (y >= 295)
        self.assertGreaterEqual(bbox[0], 210, f"Adaptive ROI included projection screen: {bbox}")
        self.assertLessEqual(bbox[2], 625, f"Adaptive ROI exceeded board right edge: {bbox}")
        self.assertLessEqual(bbox[3], 305, f"Adaptive ROI included bottom wall: {bbox}")

        gt_crop = gt.crop(bbox)
        gt_arr = np.asarray(gt_crop, dtype=np.float32)

        # 5 frames where a dark moving "lecturer" blocks a different slice every frame
        lecturer_xs = [235, 315, 395, 475, 535]
        bb_dir = TEST_OUT_DIR / "bb_median_test"
        shutil.rmtree(bb_dir, ignore_errors=True)
        tracker = BlackboardTracker(bb_dir, min_median_frames=3, min_sample_interval_sec=1.0)
        single_maes = []
        for idx, lx in enumerate(lecturer_xs):
            fr = gt.copy()
            fd = ImageDraw.Draw(fr)
            fd.rectangle([lx, 65, lx + 80, 290], fill=(15, 15, 18))
            raw_crop_arr = np.asarray(fr.crop(bbox), dtype=np.float32)
            single_maes.append(float(np.abs(raw_crop_arr - gt_arr).mean()))
            tracker.process_frame(fr, lecture_ts=idx * 2.0)

        recs = tracker.finalize()
        self.assertGreaterEqual(len(recs), 1)
        last_rec = recs[-1]
        self.assertGreaterEqual(last_rec.frames_merged, 3)

        med_img = Image.open(last_rec.raw_path).convert("RGB")
        med_arr = np.asarray(med_img, dtype=np.float32)
        med_mae = float(np.abs(med_arr - gt_arr).mean())
        self.assertLess(
            med_mae,
            6.0,
            f"Temporal median failed to erase lecturer: med_mae={med_mae:.2f}, single_maes={[round(x,2) for x in single_maes]}",
        )
        print(
            f"[PASS] Test 5 BB median: bbox={bbox}, frames_merged={last_rec.frames_merged}, "
            f"single_mae={min(single_maes):.2f} -> med_mae={med_mae:.2f}"
        )

    def test_06_own_browser_sink_reuse_and_zero_pycaw_warnings(self) -> None:
        if not _IS_CI:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                sinks = loopback_recorder.list_virtual_sinks()
            com_warns = [w for w in caught if "COMError" in str(w.message)]
            self.assertEqual(len(com_warns), 0, f"Unexpected COMError warnings: {[str(w.message) for w in com_warns]}")
            self.assertGreaterEqual(len(sinks), 1)

        fake_sinks = [
            loopback_recorder.VirtualSinkInfo(
                keyword="Steam Streaming Speakers",
                sink_label="扬声器 (Steam Streaming Speakers)",
                render_index=25, render_name="扬声器 (Steam Streaming Speakers)",
                loopback_index=34, loopback_name="扬声器 (Steam Streaming Speakers) [Loopback]",
                sample_rate=48000, channels=2, active=True, muted=False, peak=0.25, idle=False,
            ),
            loopback_recorder.VirtualSinkInfo(
                keyword="网易虚拟音频设备",
                sink_label="扬声器 (网易虚拟音频设备)",
                render_index=26, render_name="扬声器 (网易虚拟音频设备)",
                loopback_index=35, loopback_name="扬声器 (网易虚拟音频设备) [Loopback]",
                sample_rate=48000, channels=2, active=True, muted=False, peak=0.0, idle=True,
            ),
        ]
        with mock.patch.object(loopback_recorder, "list_virtual_sinks", return_value=fake_sinks):
            reused = loopback_recorder.pick_idle_virtual_sink(reuse_label="扬声器 (Steam Streaming Speakers)")
            self.assertEqual(reused.keyword, "Steam Streaming Speakers")
            fresh = loopback_recorder.pick_idle_virtual_sink(reuse_label=None)
            self.assertEqual(fresh.keyword, "网易虚拟音频设备")
        print(f"[PASS] Test 6 Sink reuse: zero COMError warnings, reused={reused.keyword}, fresh={fresh.keyword}")

    def test_07_session_list_parser_and_queue_ui(self) -> None:
        self.assertEqual(parse_session_list("37,38,39"), [37, 38, 39])
        self.assertEqual(parse_session_list("01,3-5,3"), [1, 3, 4, 5])
        self.assertEqual(parse_session_list("10-8"), [10, 9, 8])
        if _IS_CI:
            print("[PASS] Test 7 parser assertions verified (CI skips headless Chrome UI)")
            return

        html = """<!doctype html><html><head><meta charset="utf-8"><title>HDU_QUEUE_MOCK</title></head>
<body>
  <video id="v1" duration="10" playsinline></video>
  <div class="splitpanes__pane right-pane">
    <div class="module-tab"><div class="tab-item active">节次</div></div>
    <div class="course-list-wrapper">
      <div class="list-item student selected">
        <div class="list-index"><div class="index">01</div></div>
        <div class="list-item__right">
          <div class="list-item__right-top"><div class="title sle">第1周 - 第1节</div></div>
          <div class="list-item__right-bottom"><div class="bottom-left sle">2026-09-17 10:00</div></div>
        </div>
      </div>
      <div class="list-item student">
        <div class="list-index"><div class="index">02</div></div>
        <div class="list-item__right">
          <div class="list-item__right-top"><div class="title sle">第1周 - 第2节</div></div>
          <div class="list-item__right-bottom"><div class="bottom-left sle">2026-09-17 10:50</div></div>
        </div>
      </div>
    </div>
  </div>
  <script>
    document.querySelectorAll('.course-list-wrapper .list-item').forEach(item => {
      item.addEventListener('click', () => {
        document.querySelectorAll('.course-list-wrapper .list-item').forEach(x => x.classList.remove('selected'));
        item.classList.add('selected');
      });
    });
  </script>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                b = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()
        tmp_prof = Path(tempfile.mkdtemp(prefix="hdu_q_", dir=str(TEST_OUT_DIR)))
        proc = launch_hdu_browser(
            url=f"http://127.0.0.1:{http_port}/",
            browser="chrome",
            port=cdp_port,
            profile_dir=tmp_prof,
            window_size=(1280, 720),
            headless=True,
        )
        try:
            target = find_page_target(port=cdp_port, url_match=f"127.0.0.1:{http_port}", wait_seconds=10.0)
            cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=8.0)
            try:
                sessions = cdp.list_hdu_sessions()
                self.assertEqual([s["num"] for s in sessions], [1, 2])
                self.assertTrue(sessions[0]["selected"])
                sel = cdp.select_hdu_session(2, wait_seconds=1.5)
                self.assertTrue(sel["changed"])
                after = cdp.list_hdu_sessions()
                self.assertTrue(after[1]["selected"])
                self.assertFalse(after[0]["selected"])
                print(f"[PASS] Test 7 Queue UI: sessions={len(sessions)}, switched to 02")
            finally:
                cdp.close()
        finally:
            _kill_process_tree(proc.pid, proc)
            httpd.shutdown()
            httpd.server_close()
            _cleanup_path(tmp_prof)

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome + dual virtual audio loopback sinks")
    def test_08_dual_virtual_sink_concurrent_headless_windows(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="hdu_dual_", dir=str(TEST_OUT_DIR)))
        prof_dir = tmp_dir / "profile"
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg, "ffmpeg required"

        def make_tone_mp4(tag: str, freq: int, bg1: tuple[int, int, int], bg2: tuple[int, int, int]) -> bytes:
            p1, p2 = tmp_dir / f"{tag}_1.png", tmp_dir / f"{tag}_2.png"
            try:
                font = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 48)
            except Exception:
                font = ImageFont.load_default()
            im1 = Image.new("RGB", (800, 600), bg1)
            ImageDraw.Draw(im1).text((40, 240), f"{tag} SLIDE 1 ({freq}Hz)", fill=(15, 15, 15), font=font)
            im1.save(p1)
            im2 = Image.new("RGB", (800, 600), bg2)
            ImageDraw.Draw(im2).text((40, 240), f"{tag} SLIDE 2 ({freq}Hz)", fill=(245, 245, 245), font=font)
            im2.save(p2)
            ctxt = tmp_dir / f"{tag}_slides.txt"
            ctxt.write_text(
                f"file '{p1.as_posix()}'\nduration 2.5\n"
                f"file '{p2.as_posix()}'\nduration 3.5\n"
                f"file '{p2.as_posix()}'\n",
                encoding="utf-8",
            )
            out_mp4 = tmp_dir / f"{tag}.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(ctxt),
                    "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=6",
                    "-vf", "fps=15,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-b:a", "96k",
                    "-t", "6",
                    "-movflags", "+faststart",
                    str(out_mp4),
                ],
                check=True,
            )
            return out_mp4.read_bytes()

        a_bytes = make_tone_mp4("STREAM_A", 440, (240, 246, 255), (25, 65, 130))
        b_bytes = make_tone_mp4("STREAM_B", 880, (255, 244, 236), (140, 45, 45))

        page_tpl = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{margin:0;background:#111;}} video{{width:800px;height:600px;}}</style></head>
<body><video id="v" src="/{mp4}" playsinline></video></body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == "/a.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(a_bytes)))
                    self.end_headers()
                    self.wfile.write(a_bytes)
                elif self.path == "/b.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(b_bytes)))
                    self.end_headers()
                    self.wfile.write(b_bytes)
                elif self.path == "/b":
                    b = page_tpl.format(title="DUAL_B", mp4="b.mp4").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                else:
                    b = page_tpl.format(title="DUAL_A", mp4="a.mp4").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()

        sinks = loopback_recorder.list_virtual_sinks()
        steam_sink = next((s for s in sinks if "Steam Streaming Speakers" in s.keyword), None)
        ne_sink = next((s for s in sinks if "网易虚拟音频设备" in s.keyword), None)
        self.assertIsNotNone(steam_sink, "Steam Streaming Speakers required for dual test")
        self.assertIsNotNone(ne_sink, "网易虚拟音频设备 required for dual test")

        proc = launch_hdu_browser(
            url=f"http://127.0.0.1:{http_port}/a",
            browser="chrome",
            port=cdp_port,
            profile_dir=prof_dir,
            window_size=(1280, 720),
            extra_origins=[f"http://127.0.0.1:{http_port},*"],
            headless=True,
        )
        results: dict[str, dict[str, object]] = {}
        try:
            tgt_a = find_page_target(port=cdp_port, url_match=f"127.0.0.1:{http_port}/a", wait_seconds=10.0)
            tgt_b = create_browser_window_target(cdp_port, f"http://127.0.0.1:{http_port}/b", width=1280, height=720)
            go_flag = tmp_dir / "go.flag"

            # Run each virtual-sink worker in its own Python subprocess so PortAudio / PyAudioWPatch
            # global device tables never collide across threads in one process.
            worker_code = r"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from audio.loopback_recorder import VirtualLoopbackRecorder, pick_idle_virtual_sink
from browser.cdp_bridge import CDPClient
from vision.slide_dedup import SlideDeduplicator

ws_url, sink_kw, out_dir, go_path, res_path = sys.argv[2:7]
out_sub = Path(out_dir)
out_sub.mkdir(parents=True, exist_ok=True)
sink = pick_idle_virtual_sink(preferred_keyword=sink_kw)
mp3 = out_sub / "audio.mp3"
dedup = SlideDeduplicator(out_sub / "slides", ink_debounce_frames=1)
rec = VirtualLoopbackRecorder(mp3, sink=sink, silence_guard_seconds=5.0)
cdp = CDPClient(ws_url, timeout=10.0)
try:
    cdp.enable_page()
    cdp.wait_for_videos(timeout=15.0, require_ready=True, wait_hdu_ui=False)
    hook = cdp.install_audio_sink_hook([sink.keyword])
    rec.start()
    while not Path(go_path).exists():
        time.sleep(0.05)
    cdp.set_playback_state(True)
    rec.set_playback_active(True)
    t0 = time.monotonic()
    while (time.monotonic() - t0) < 4.8:
        img = cdp.capture_screenshot_pil("png")
        dedup.process_frame(img.crop((0, 0, 800, 600)), lecture_ts=time.monotonic() - t0)
        time.sleep(0.55)
    cdp.set_playback_state(False)
    stats = rec.stop()
    slides = dedup.finalize()
    Path(res_path).write_text(json.dumps({
        "mp3": str(mp3),
        "hook_label": hook.get("targetLabel"),
        "hook_err": hook.get("lastError"),
        "max_rms": stats.get("max_rms", 0.0),
        "slides": len(slides),
    }, ensure_ascii=False), encoding="utf-8")
finally:
    cdp.close()
"""
            worker_script = tmp_dir / "dual_worker.py"
            worker_script.write_text(worker_code, encoding="utf-8")
            res_a_path = tmp_dir / "res_a.json"
            res_b_path = tmp_dir / "res_b.json"

            pa_proc = subprocess.Popen(
                [sys.executable, str(worker_script), str(PROJECT_ROOT), tgt_a["webSocketDebuggerUrl"], steam_sink.keyword, str(tmp_dir / "sess_a"), str(go_flag), str(res_a_path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            pb_proc = subprocess.Popen(
                [sys.executable, str(worker_script), str(PROJECT_ROOT), tgt_b["webSocketDebuggerUrl"], ne_sink.keyword, str(tmp_dir / "sess_b"), str(go_flag), str(res_b_path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(2.5)
            go_flag.write_text("go", encoding="utf-8")
            _, err_a = pa_proc.communicate(timeout=35.0)
            _, err_b = pb_proc.communicate(timeout=35.0)
            self.assertEqual(pa_proc.returncode, 0, f"Worker A failed: {err_a}")
            self.assertEqual(pb_proc.returncode, 0, f"Worker B failed: {err_b}")
            results["A"] = json.loads(res_a_path.read_text(encoding="utf-8"))
            results["B"] = json.loads(res_b_path.read_text(encoding="utf-8"))

            def measure_tone_db(mp3_path: str) -> tuple[float, float, float]:
                raw = subprocess.run(
                    [ffmpeg, "-loglevel", "error", "-i", mp3_path, "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
                    capture_output=True, check=True,
                ).stdout
                arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                # Trim leading/trailing 0.5s silence
                if arr.size > 24000:
                    arr = arr[8000:-8000]
                spec = np.abs(np.fft.rfft(arr * np.hanning(arr.size)))
                freqs = np.fft.rfftfreq(arr.size, d=1.0 / 16000.0)
                peak_freq = float(freqs[int(np.argmax(spec))])

                def band(f0: float) -> float:
                    return float(spec[(freqs >= f0 - 20) & (freqs <= f0 + 20)].max())

                m440, m880 = band(440.0), band(880.0)
                ratio_db = 20.0 * float(np.log10((m440 + 1e-6) / (m880 + 1e-6)))
                return peak_freq, ratio_db, -ratio_db

            pa, iso_a, _ = measure_tone_db(str(results["A"]["mp3"]))
            pb, _, iso_b = measure_tone_db(str(results["B"]["mp3"]))

            self.assertTrue(abs(pa - 440.0) <= 20.0, f"Stream A peak={pa:.1f}Hz, res={results['A']}")
            self.assertGreaterEqual(iso_a, 20.0, f"Stream A isolation={iso_a:.1f} dB (<20 dB)")
            self.assertGreaterEqual(int(results["A"]["slides"]), 2, f"Stream A slides={results['A']['slides']}")

            self.assertTrue(abs(pb - 880.0) <= 20.0, f"Stream B peak={pb:.1f}Hz, res={results['B']}")
            self.assertGreaterEqual(iso_b, 20.0, f"Stream B isolation={iso_b:.1f} dB (<20 dB)")
            self.assertGreaterEqual(int(results["B"]["slides"]), 2, f"Stream B slides={results['B']['slides']}")

            print(
                f"[PASS] Test 8 Dual-Sink Concurrent: "
                f"A(Steam) peak={pa:.1f}Hz iso={iso_a:.1f}dB slides={results['A']['slides']} | "
                f"B(NetEase) peak={pb:.1f}Hz iso={iso_b:.1f}dB slides={results['B']['slides']}"
            )
        finally:
            close_cdp_browser(port=cdp_port, profile_dir=prof_dir, wait_seconds=6.0)
            _kill_process_tree(proc.pid, proc)
            httpd.shutdown()
            httpd.server_close()
            stray = _find_profile_browser_procs(prof_dir)
            self.assertEqual(len(stray), 0, f"Stray dual-test Chrome procs: {[p.pid for p in stray]}")
            _cleanup_path(tmp_dir)

    def test_09_ptz_pan_gate_and_smart_screen_filter(self) -> None:
        w, h = 640, 360
        try:
            font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 28)
        except Exception:
            font = ImageFont.load_default()

        # 1. Green chalkboard base with strong vertical structure + chalk text
        board = Image.new("RGB", (w, h), (26, 60, 44))
        d = ImageDraw.Draw(board)
        d.rectangle([0, 0, 20, h], fill=(170, 175, 180))
        d.rectangle([280, 0, 295, h], fill=(180, 182, 185))  # vertical divider seam
        d.text((60, 100), "div E = rho / eps0", fill=(238, 242, 235), font=font)
        d.text((330, 160), "curl B = mu0 J", fill=(238, 242, 235), font=font)

        # Stationary camera with moving lecturer block -> pan MUST be False
        board_lec = board.copy()
        ImageDraw.Draw(board_lec).rectangle([420, 70, 500, 320], fill=(14, 14, 18))
        t_a = np.asarray(board.resize((160, 100), Image.Resampling.BILINEAR), dtype=np.float32)
        t_lec = np.asarray(board_lec.resize((160, 100), Image.Resampling.BILINEAR), dtype=np.float32)
        self.assertFalse(_detect_camera_pan(t_a, t_lec), "Stationary board with lecturer falsely flagged as pan")

        # Global horizontal PTZ shift by +28px -> pan MUST be True
        shifted = Image.new("RGB", (w, h), (26, 60, 44))
        shifted.paste(board, (28, 0))
        t_shift = np.asarray(shifted.resize((160, 100), Image.Resampling.BILINEAR), dtype=np.float32)
        self.assertTrue(_detect_camera_pan(t_a, t_shift), "Horizontal PTZ pan of +28px not detected")

        # Tracker resets _scene_frames on pan instead of stacking double-exposure ghost
        pan_dir = TEST_OUT_DIR / "bb_pan_test"
        shutil.rmtree(pan_dir, ignore_errors=True)
        tr = BlackboardTracker(pan_dir, min_median_frames=3, min_sample_interval_sec=1.0, adaptive_roi=False)
        tr.process_frame(board, lecture_ts=0.0)
        tr.process_frame(board, lecture_ts=2.0)
        self.assertEqual(len(tr._scene_frames), 2)
        tr.process_frame(shifted, lecture_ts=4.0)
        self.assertEqual(len(tr._scene_frames), 0, "Expected _scene_frames reset on PTZ pan")

        # 2. Bright electronic smart-screen classroom frame -> filtered out when skip_bright_screens=True
        screen = Image.new("RGB", (w, h), (225, 228, 232))
        sd = ImageDraw.Draw(screen)
        sd.rectangle([280, 40, 620, 310], fill=(248, 248, 250), outline=(40, 40, 40), width=4)
        sd.text((310, 140), "PPT SMART SCREEN", fill=(20, 20, 20), font=font)
        box = (int(w * 0.42), int(h * 0.09), int(w * 0.98), int(h * 0.88))
        self.assertFalse(is_chalkboard_frame(screen, box))
        self.assertTrue(is_chalkboard_frame(board, box))

        scr_dir = TEST_OUT_DIR / "bb_screen_skip"
        shutil.rmtree(scr_dir, ignore_errors=True)
        tr_scr = BlackboardTracker(scr_dir, skip_bright_screens=True, adaptive_roi=False)
        for i in range(4):
            tr_scr.process_frame(screen, lecture_ts=i * 4.0)
        self.assertEqual(len(tr_scr.finalize()), 0, "Smart-screen frames should not emit blackboard snapshots")
        print("[PASS] Test 9 PTZ pan gate + smart-screen filter verified")

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome + dual virtual audio loopback sinks")
    def test_10_cli_parallel_2_queue_e2e(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="hdu_par2_", dir=str(TEST_OUT_DIR)))
        prof_dir = tmp_dir / "profile"
        out_root = tmp_dir / "out"
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg, "ffmpeg required"

        def make_mp4(name: str, freq: int, color: tuple[int, int, int]) -> bytes:
            p = tmp_dir / f"{name}.png"
            im = Image.new("RGB", (800, 600), color)
            ImageDraw.Draw(im).text((40, 260), f"{name} {freq}Hz", fill=(10, 10, 10))
            im.save(p)
            out_mp4 = tmp_dir / f"{name}.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y", "-loglevel", "error",
                    "-loop", "1", "-i", str(p),
                    "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=6",
                    "-vf", "fps=15,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-b:a", "96k",
                    "-t", "6", "-movflags", "+faststart",
                    str(out_mp4),
                ],
                check=True,
            )
            return out_mp4.read_bytes()

        s1_bytes = make_mp4("S01", 440, (240, 246, 255))
        s2_bytes = make_mp4("S02", 880, (255, 244, 232))

        html = """<!doctype html><html><head><meta charset="utf-8"><title>HDU_PAR2_MOCK</title>
<style>body{margin:0;background:#111;color:#fff;font-family:sans-serif;display:flex;}
video{width:760px;height:570px;} .control-popper{display:none;}</style></head><body>
  <video id="v1" src="/s1.mp4" playsinline></video>
  <div class="control-btn play-btn"></div>
  <div class="video-layout-panel">
    <div class="video-layout-row"><div class="video-layout-row__label">屏幕数量</div><div class="video-layout-segment"><button class="video-layout-segment__item active">单屏</button><button class="video-layout-segment__item">双屏</button></div></div>
    <div class="video-layout-row"><div class="video-layout-row__label">布局模式</div><div class="video-layout-segment video-layout-segment--icon"><button class="video-layout-segment__item video-layout-segment__item--icon active"><svg><use xlink:href="#icon-float-icon"></use></svg></button><button class="video-layout-segment__item video-layout-segment__item--icon"><svg><use xlink:href="#icon-split-icon"></use></svg></button></div></div>
    <div class="video-layout-row"><div class="video-layout-row__label">流畅模式</div><div class="video-layout-segment"><button class="video-layout-segment__item">关闭</button><button class="video-layout-segment__item active">开启</button></div></div>
  </div>
  <div class="control-popper"><div class="popper-content"><ul class="popper-ul"><li>2X</li><li class="active">1X</li></ul></div><span class="popper-text">倍速</span></div>
  <div class="control-popper"><div class="popper-content"><ul class="popper-ul"><li>教师1</li><li class="active">PPT</li></ul></div><span class="popper-text">声道</span></div>
  <div class="splitpanes__pane right-pane">
    <div class="module-tab"><div class="tab-item active">节次</div></div>
    <div class="course-list-wrapper">
      <div class="list-item student selected" data-src="/s1.mp4"><div class="list-index"><div class="index">01</div></div><div class="list-item__right"><div class="list-item__right-top"><div class="title sle">Session 01</div></div><div class="list-item__right-bottom"><div class="bottom-left sle">440Hz</div></div></div></div>
      <div class="list-item student" data-src="/s2.mp4"><div class="list-index"><div class="index">02</div></div><div class="list-item__right"><div class="list-item__right-top"><div class="title sle">Session 02</div></div><div class="list-item__right-bottom"><div class="bottom-left sle">880Hz</div></div></div></div>
    </div>
  </div>
  <script>
    const v = document.getElementById('v1');
    document.querySelectorAll('.video-layout-segment').forEach(seg => seg.querySelectorAll('button').forEach(b => b.addEventListener('click', () => { seg.querySelectorAll('button').forEach(x => x.classList.remove('active')); b.classList.add('active'); })));
    document.querySelectorAll('.control-popper').forEach(pop => { const k = pop.querySelector('.popper-text').textContent.trim(); pop.querySelectorAll('li').forEach(li => li.addEventListener('click', () => { pop.querySelectorAll('li').forEach(x => x.classList.remove('active')); li.classList.add('active'); if (k === '倍速') v.playbackRate = parseFloat(li.textContent.replace('X','')) || 1; })); });
    document.querySelector('.play-btn').addEventListener('click', () => { v.paused ? v.play().catch(()=>{}) : v.pause(); });
    document.querySelectorAll('.course-list-wrapper .list-item').forEach(item => item.addEventListener('click', () => {
      document.querySelectorAll('.course-list-wrapper .list-item').forEach(x => x.classList.remove('selected'));
      item.classList.add('selected');
      v.pause();
      v.src = item.dataset.src;
      v.load();
    }));
  </script>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == "/s1.mp4":
                    b, ct = s1_bytes, "video/mp4"
                elif self.path == "/s2.mp4":
                    b, ct = s2_bytes, "video/mp4"
                else:
                    b, ct = html.encode("utf-8"), "text/html; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()
        try:
            rc = cli_main([
                "record",
                "--course", "par_e2e",
                "--sessions", "1,2",
                "--parallel", "2",
                "--out-root", str(out_root),
                "--port", str(cdp_port),
                "--profile-dir", str(prof_dir),
                "--headless-url", f"http://127.0.0.1:{http_port}/",
                "--extra-origin", f"http://127.0.0.1:{http_port},*",
                "--width", "1280",
                "--height", "720",
                "--speed", "2.0",
                "--fps", "1.0",
                "--max-minutes", "0.2",
            ])
            self.assertEqual(rc, 0)
            qm_path = out_root / "par_e2e" / "queue_manifest.json"
            self.assertTrue(qm_path.is_file())
            qm = json.loads(qm_path.read_text(encoding="utf-8"))
            self.assertEqual(qm["parallel_workers"], 2)
            by_sess = {r["session"]: r for r in qm["results"]}
            self.assertEqual(by_sess["S01"]["status"], "ok")
            self.assertEqual(by_sess["S02"]["status"], "ok")
            self.assertEqual(by_sess["S01"]["visual_mode"], "v2_ok")
            self.assertEqual(by_sess["S02"]["visual_mode"], "v2_ok")
            self.assertGreaterEqual(by_sess["S01"]["effective_speed"], 1.9)
            self.assertGreaterEqual(by_sess["S02"]["effective_speed"], 1.9)

            def tone_stats(mp3_path: Path) -> tuple[float, float, float]:
                raw = subprocess.run(
                    [ffmpeg, "-loglevel", "error", "-i", str(mp3_path), "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
                    capture_output=True, check=True,
                ).stdout
                arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                if arr.size > 16000:
                    arr = arr[4000:-4000]
                spec = np.abs(np.fft.rfft(arr * np.hanning(arr.size)))
                freqs = np.fft.rfftfreq(arr.size, d=1.0 / 16000.0)
                peak = float(freqs[int(np.argmax(spec))])

                def band(f0: float) -> float:
                    return float(spec[(freqs >= f0 - 20) & (freqs <= f0 + 20)].max())

                m440, m880 = band(440.0), band(880.0)
                iso = 20.0 * float(np.log10((m440 + 1e-6) / (m880 + 1e-6)))
                return peak, iso, -iso

            from core.timeline import load_session_manifest
            _, m1_path, _ = load_session_manifest(out_root / "par_e2e" / "S01")
            _, m2_path, _ = load_session_manifest(out_root / "par_e2e" / "S02")
            p1, iso1, _ = tone_stats(m1_path.parent / "audio.mp3")
            p2, _, iso2 = tone_stats(m2_path.parent / "audio.mp3")
            self.assertTrue(abs(p1 - 440.0) <= 20.0, f"S01 peak={p1:.1f}Hz")
            self.assertGreaterEqual(iso1, 20.0, f"S01 iso={iso1:.1f}dB")
            self.assertTrue(abs(p2 - 880.0) <= 20.0, f"S02 peak={p2:.1f}Hz")
            self.assertGreaterEqual(iso2, 20.0, f"S02 iso={iso2:.1f}dB")

            stray = _find_profile_browser_procs(prof_dir)
            self.assertEqual(len(stray), 0, f"Stray parallel-test Chrome procs: {[p.pid for p in stray]}")
            print(
                f"[PASS] Test 10 CLI --parallel 2: S01({p1:.1f}Hz, {iso1:.1f}dB, {by_sess['S01']['effective_speed']}x) | "
                f"S02({p2:.1f}Hz, {iso2:.1f}dB, {by_sess['S02']['effective_speed']}x) | stray=0"
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
            _cleanup_path(tmp_dir)

    def test_11_resume_helper_and_voicemeeter_sink_matching(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="hdu_resume_", dir=str(TEST_OUT_DIR)))
        try:
            missing_dir = tmp_dir / "S01"
            self.assertFalse(_is_session_completed(missing_dir))

            no_manifest = tmp_dir / "S02"
            no_manifest.mkdir()
            (no_manifest / "audio.mp3").write_bytes(b"0" * 30000)
            self.assertFalse(_is_session_completed(no_manifest))

            partial = tmp_dir / "S03"
            partial.mkdir()
            (partial / "manifest.json").write_text(
                json.dumps({"stop_reason": "max_minutes_reached", "audio": {"silence_alert": False, "file_bytes": 50000}}),
                encoding="utf-8",
            )
            self.assertFalse(_is_session_completed(partial))

            silent = tmp_dir / "S04"
            silent.mkdir()
            (silent / "manifest.json").write_text(
                json.dumps({"stop_reason": "video_ended", "audio": {"silence_alert": True, "file_bytes": 50000}}),
                encoding="utf-8",
            )
            self.assertFalse(_is_session_completed(silent))

            done = tmp_dir / "S05"
            done.mkdir()
            (done / "audio.mp3").write_bytes(b"\x00" * 50000)
            (done / "manifest.json").write_text(
                json.dumps({"stop_reason": "video_ended", "audio": {"silence_alert": False, "file_bytes": 50000}}),
                encoding="utf-8",
            )
            self.assertTrue(_is_session_completed(done))

            missing_mp3 = tmp_dir / "S06"
            missing_mp3.mkdir()
            (missing_mp3 / "manifest.json").write_text(
                json.dumps({"stop_reason": "video_ended", "audio": {"silence_alert": False, "file_bytes": 50000}}),
                encoding="utf-8",
            )
            self.assertFalse(_is_session_completed(missing_mp3))

            fake_4_sinks = [
                loopback_recorder.VirtualSinkInfo(
                    keyword="Steam Streaming Speakers", sink_label="扬声器 (Steam Streaming Speakers)",
                    render_index=25, render_name="扬声器 (Steam Streaming Speakers)",
                    loopback_index=34, loopback_name="扬声器 (Steam Streaming Speakers) [Loopback]",
                    sample_rate=48000, channels=2, active=True, muted=False, peak=0.0, idle=True,
                ),
                loopback_recorder.VirtualSinkInfo(
                    keyword="网易虚拟音频设备", sink_label="扬声器 (网易虚拟音频设备)",
                    render_index=26, render_name="扬声器 (网易虚拟音频设备)",
                    loopback_index=35, loopback_name="扬声器 (网易虚拟音频设备) [Loopback]",
                    sample_rate=48000, channels=2, active=True, muted=False, peak=0.0, idle=True,
                ),
                loopback_recorder.VirtualSinkInfo(
                    keyword="VoiceMeeter Input", sink_label="VoiceMeeter Input (VB-Audio VoiceMeeter VAIO)",
                    render_index=28, render_name="VoiceMeeter Input (VB-Audio VoiceMeeter VAIO)",
                    loopback_index=38, loopback_name="VoiceMeeter Input (VB-Audio VoiceMeeter VAIO) [Loopback]",
                    sample_rate=48000, channels=2, active=True, muted=False, peak=0.0, idle=True,
                ),
                loopback_recorder.VirtualSinkInfo(
                    keyword="VoiceMeeter Aux Input", sink_label="VoiceMeeter Aux Input (VB-Audio VoiceMeeter AUX VAIO)",
                    render_index=29, render_name="VoiceMeeter Aux Input (VB-Audio VoiceMeeter AUX VAIO)",
                    loopback_index=39, loopback_name="VoiceMeeter Aux Input (VB-Audio VoiceMeeter AUX VAIO) [Loopback]",
                    sample_rate=48000, channels=2, active=True, muted=False, peak=0.0, idle=True,
                ),
            ]
            with mock.patch.object(loopback_recorder, "list_virtual_sinks", return_value=fake_4_sinks):
                hit = loopback_recorder.pick_idle_virtual_sink(preferred_keyword="voicemeeter aux input")
                self.assertEqual(hit.render_index, 29)
                reused = loopback_recorder.pick_idle_virtual_sink(reuse_label="voicemeeter input (vb-audio voicemeeter vaio)")
                self.assertEqual(reused.render_index, 28)
            print("[PASS] Test 11 resume helper + VoiceMeeter 4-sink matching verified")
        finally:
            _cleanup_path(tmp_dir)

    @unittest.skipIf(_IS_CI, "Requires local Windows Chrome")
    def test_12_select_hdu_session_delayed_sidebar_mount(self) -> None:
        html = """<!doctype html><html><head><meta charset="utf-8"><title>HDU_DELAY_SIDEBAR</title></head>
<body>
  <video id="v1" duration="10" playsinline></video>
  <div class="splitpanes__pane right-pane">
    <div class="module-tab"><div class="tab-item active">节次</div></div>
    <div class="course-list-wrapper" id="mount"></div>
  </div>
  <script>
    setTimeout(() => {
      document.getElementById('mount').innerHTML = `
        <div class="list-item student selected">
          <div class="list-index"><div class="index">01</div></div>
          <div class="list-item__right"><div class="list-item__right-top"><div class="title sle">S1</div></div><div class="list-item__right-bottom"><div class="bottom-left sle">t1</div></div></div>
        </div>
        <div class="list-item student">
          <div class="list-index"><div class="index">02</div></div>
          <div class="list-item__right"><div class="list-item__right-top"><div class="title sle">S2</div></div><div class="list-item__right-bottom"><div class="bottom-left sle">t2</div></div></div>
        </div>`;
      document.querySelectorAll('.course-list-wrapper .list-item').forEach(item => {
        item.addEventListener('click', () => {
          document.querySelectorAll('.course-list-wrapper .list-item').forEach(x => x.classList.remove('selected'));
          item.classList.add('selected');
        });
      });
    }, 1200);
  </script>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                b = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        http_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        cdp_port = find_free_port()
        tmp_prof = Path(tempfile.mkdtemp(prefix="hdu_delay_", dir=str(TEST_OUT_DIR)))
        proc = launch_hdu_browser(
            url=f"http://127.0.0.1:{http_port}/",
            browser="chrome",
            port=cdp_port,
            profile_dir=tmp_prof,
            window_size=(1280, 720),
            headless=True,
        )
        try:
            target = find_page_target(port=cdp_port, url_match=f"127.0.0.1:{http_port}", wait_seconds=10.0)
            cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=8.0)
            try:
                sel = cdp.select_hdu_session(2, wait_seconds=10.0)
                self.assertTrue(sel["changed"])
                after = cdp.list_hdu_sessions()
                self.assertTrue(after[1]["selected"])
                with self.assertRaises(ValueError):
                    cdp.select_hdu_session(99, wait_seconds=1.5)
                print("[PASS] Test 12 delayed sidebar polling + missing-session error succeeded")
            finally:
                cdp.close()
        finally:
            _kill_process_tree(proc.pid, proc)
            httpd.shutdown()
            httpd.server_close()
            _cleanup_path(tmp_prof)


if __name__ == "__main__":
    unittest.main(verbosity=2)
