"""Win32 PrintWindow(PW_RENDERFULLCONTENT) background capture & health monitor.

Handles:
- 64-bit safe Per-Monitor V2 DPI awareness (`ctypes.c_void_p(-4)`).
- Finding Chrome/Edge top-level HWND by process tree or window title.
- Full GDI resource cleanup on every frame.
- Detecting minimized windows, non-black solid-color video vanish (`std < 2.0`),
  and frozen frames (`MAD == 0` for >15s while audio is active) -> `fallback_v3`.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Any

import numpy as np
from PIL import Image

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

# 64-bit safe DPI awareness: -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
try:
    DPI_AWARE_V2_OK = bool(user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
except Exception:
    DPI_AWARE_V2_OK = False

PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0

user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, ctypes.c_void_p]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def find_browser_hwnd(
    root_pid: int | None = None,
    title_substr: str = "",
    preferred_classes: tuple[str, ...] = ("Chrome_WidgetWin_1",),
) -> int | None:
    """Locate the top-level browser HWND matching a PID tree and/or title substring."""
    allowed_pids: set[int] | None = None
    if root_pid is not None:
        allowed_pids = {int(root_pid)}
        try:
            import psutil

            proc = psutil.Process(int(root_pid))
            for ch in proc.children(recursive=True):
                allowed_pids.add(ch.pid)
        except Exception:
            pass

    candidates: list[tuple[int, int, str]] = []  # (score, hwnd, title)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        if preferred_classes and cls_buf.value not in preferred_classes:
            return True

        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        if allowed_pids is not None and pid_val.value not in allowed_pids:
            return True

        txt_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, txt_buf, 512)
        title = txt_buf.value or ""
        if title_substr and title_substr.lower() not in title.lower():
            return True

        rc = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc))
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if user32.IsIconic(hwnd) or (w >= 250 and h >= 180):
            score = (w * h) if not user32.IsIconic(hwnd) else 1
            if title_substr and title_substr.lower() in title.lower():
                score += 10_000_000
            candidates.append((score, int(hwnd), title))
        return True

    user32.EnumWindows(enum_proc(cb), 0)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def capture_window_pil(hwnd: int) -> tuple[Image.Image | None, dict[str, Any]]:
    """Capture a window using PrintWindow(PW_RENDERFULLCONTENT=2) into an RGB PIL Image."""
    if not hwnd or not user32.IsWindow(hwnd):
        return None, {"status": "invalid_hwnd"}
    if user32.IsIconic(hwnd):
        return None, {"status": "minimized"}

    rc = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
        return None, {"status": "rect_failed"}
    w = rc.right - rc.left
    h = rc.bottom - rc.top
    if w < 300 or h < 200:
        return None, {"status": "minimized_or_too_small", "size": [w, h], "rect": [rc.left, rc.top, rc.right, rc.bottom]}

    hdc_win = 0
    hdc_mem = 0
    hbmp = 0
    old_obj = None
    try:
        hdc_win = user32.GetWindowDC(hwnd)
        if not hdc_win:
            return None, {"status": "get_dc_failed"}
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        if not hdc_mem:
            return None, {"status": "create_dc_failed"}
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        if not hbmp:
            return None, {"status": "create_bitmap_failed"}
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)

        ok = bool(user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
        if not ok:
            return None, {"status": "printwindow_failed"}

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        rows = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if rows == 0:
            return None, {"status": "get_dibits_failed"}

        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
        rgb = arr[:, :, [2, 1, 0]].copy()  # BGRA -> RGB
        return Image.fromarray(rgb), {
            "status": "ok",
            "size": [w, h],
            "rect": [rc.left, rc.top, rc.right, rc.bottom],
        }
    finally:
        if hdc_mem and old_obj:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hdc_win:
            user32.ReleaseDC(hwnd, hdc_win)


def cdp_video_rect_to_window_px(
    img_size: tuple[int, int],
    telemetry: dict[str, Any],
    rect_css: dict[str, float],
) -> tuple[int, int, int, int]:
    """Map CSS `<video>.getBoundingClientRect()` to PrintWindow bitmap pixel coordinates."""
    win_w, win_h = img_size
    dpr = float(telemetry.get("dpr", 1.0) or 1.0)
    inner_w_px = int(round(float(telemetry.get("innerW", 0) or 0) * dpr))
    inner_h_px = int(round(float(telemetry.get("innerH", 0) or 0) * dpr))

    border_x = max(0, (win_w - inner_w_px) // 2) if inner_w_px > 0 else 0
    top_chrome_h = max(0, win_h - inner_h_px - border_x) if inner_h_px > 0 else 0

    x1 = border_x + int(round(float(rect_css["x"]) * dpr))
    y1 = top_chrome_h + int(round(float(rect_css["y"]) * dpr))
    x2 = border_x + int(round((float(rect_css["x"]) + float(rect_css["w"])) * dpr))
    y2 = top_chrome_h + int(round((float(rect_css["y"]) + float(rect_css["h"])) * dpr))

    x1 = max(0, min(win_w - 1, x1))
    y1 = max(0, min(win_h - 1, y1))
    x2 = max(x1 + 1, min(win_w, x2))
    y2 = max(y1 + 1, min(win_h, y2))
    return (x1, y1, x2, y2)


class WindowHealthMonitor:
    """Detects minimized, solid-color vanished, or frozen video capture states.

    Distinguishes static PPT slides (healthy while video clock/frames advance in CDP mode)
    from genuine capture stalls, records bounded anomaly intervals, and recovers cleanly.
    """

    def __init__(
        self,
        solid_std_threshold: float = 2.0,
        frozen_seconds: float = 15.0,
        min_bad_frames: int = 3,
    ):
        self.solid_std_threshold = solid_std_threshold
        self.frozen_seconds = frozen_seconds
        self.min_bad_frames = min_bad_frames

        self.visual_mode: str = "v2_ok"
        self.fallback_reason: str | None = None
        self.had_fallback: bool = False
        self.anomalies: list[dict[str, Any]] = []
        self._open_anomaly: dict[str, Any] | None = None
        self._bad_frame_streak = 0
        self._good_frame_streak = 0
        self._prev_thumb: np.ndarray | None = None
        self._prev_video_frames: int | None = None
        self._frozen_since: float | None = None
        self._start_wall: float | None = None

    def _enter_fallback(self, reason: str, now: float) -> None:
        self.visual_mode = "fallback_v3"
        self.fallback_reason = reason
        self.had_fallback = True
        if self._open_anomaly is None:
            rel_t = round(max(0.0, now - (self._start_wall or now)), 2)
            self._open_anomaly = {"reason": reason, "start_wall": rel_t, "end_wall": None}
            self.anomalies.append(self._open_anomaly)

    def _maybe_recover(self, now: float) -> None:
        if self.visual_mode == "fallback_v3":
            self._good_frame_streak += 1
            if self._good_frame_streak >= self.min_bad_frames:
                if self._open_anomaly is not None:
                    self._open_anomaly["end_wall"] = round(max(0.0, now - (self._start_wall or now)), 2)
                    self._open_anomaly = None
                self.visual_mode = "v2_ok"
                self.fallback_reason = None
        else:
            self._good_frame_streak = 0

    def update(
        self,
        capture_status: str,
        roi_img: Image.Image | None,
        audio_active: bool,
        paused: bool,
        *,
        video_frames: int | None = None,
        video_progressing: bool = False,
        capture_backend: str = "printwindow",
        now: float | None = None,
    ) -> str:
        t_now = time.monotonic() if now is None else float(now)
        if self._start_wall is None:
            self._start_wall = t_now

        if capture_status != "ok" or roi_img is None:
            self._bad_frame_streak += 1
            self._good_frame_streak = 0
            if self._bad_frame_streak >= self.min_bad_frames:
                self._enter_fallback(f"window_{capture_status}", t_now)
            return self.visual_mode

        # Check solid-color vanish (e.g. Chromium #1a1a2e hidden page bg or black screen)
        thumb = np.asarray(
            roi_img.resize((160, 120), Image.Resampling.BILINEAR), dtype=np.float32
        )
        roi_std = float(thumb.std())
        if roi_std < self.solid_std_threshold:
            self._bad_frame_streak += 1
            self._good_frame_streak = 0
            if self._bad_frame_streak >= self.min_bad_frames:
                self._enter_fallback(f"solid_color_vanish_std_{roi_std:.2f}", t_now)
            self._prev_thumb = thumb
            return self.visual_mode

        self._bad_frame_streak = 0
        frames_advancing = False
        if video_frames is not None:
            if self._prev_video_frames is not None and int(video_frames) > self._prev_video_frames:
                frames_advancing = True
            self._prev_video_frames = int(video_frames)

        # Static PPT slides naturally remain visually identical for >15s while playing.
        # In CDP mode, if playback clock/video frames are actively advancing, treat as healthy.
        is_cdp_healthy_static = capture_backend == "cdp" and (video_progressing or frames_advancing)

        if audio_active and not paused and self._prev_thumb is not None:
            mad = float(np.abs(thumb - self._prev_thumb).mean())
            if mad < 0.01 and not is_cdp_healthy_static:
                if self._frozen_since is None:
                    self._frozen_since = t_now
                elif (t_now - self._frozen_since) >= self.frozen_seconds:
                    self._good_frame_streak = 0
                    self._enter_fallback(f"frozen_roi_>{self.frozen_seconds:.0f}s", t_now)
            else:
                self._frozen_since = None
                self._maybe_recover(t_now)
        else:
            self._frozen_since = None
            self._maybe_recover(t_now)

        self._prev_thumb = thumb
        return self.visual_mode
