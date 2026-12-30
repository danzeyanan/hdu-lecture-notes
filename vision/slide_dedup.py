"""Resolution-independent PPT ROI detection & Dual-Gate slide deduplication.

Pure PIL + NumPy (no OpenCV dependency).

Dual-Gate scoring runs on a canonical 400x300 RGB representation so thresholds
stay invariant across 100%/150% DPI scaling and arbitrary window sizes, while
saved PNGs preserve the full-resolution crop:
  1. Slide Flip Gate: `ssim_mean < 0.90` OR `mad > 5.0`
  2. Red-Pen / Ink Update Gate (2-frame debounce):
     `ssim_min < 0.70` AND (`chroma_px_t40 >= 40` OR `changed_px_t35 >= 60`)
Each slide cluster collapses to its FINAL annotated frame so incremental
pen strokes never spam duplicate slides.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

CANONICAL_W = 400
CANONICAL_H = 300
BLOCK_SIZE = 16


def trim_ppt_margins(
    box: tuple[int, int, int, int],
    top_frac: float = 0.030,
    bottom_frac: float = 0.045,
    side_frac: float = 0.005,
) -> tuple[int, int, int, int]:
    """Trim podium floating toolbar (top) and Windows taskbar/clock (bottom)."""
    x1, y1, x2, y2 = box
    w = x2 - x1
    h = y2 - y1
    nx1 = x1 + int(round(w * side_frac))
    nx2 = x2 - int(round(w * side_frac))
    ny1 = y1 + int(round(h * top_frac))
    ny2 = y2 - int(round(h * bottom_frac))
    if nx2 <= nx1 + 10 or ny2 <= ny1 + 10:
        return box
    return (nx1, ny1, nx2, ny2)


def detect_ppt_roi_fallback(img: Image.Image) -> tuple[int, int, int, int]:
    """Vision fallback: locate the bright 4:3 PPT pane inside an HDU player screenshot.

    Handles both enlarged main-pane layouts (like final_step_46/75/83/89.png)
    and un-swapped layouts. Returns a trimmed RGB crop box.
    """
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    h, w, _ = arr.shape
    luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]

    # Search primarily inside left 65% where HDU video pane lives
    search_x2 = w if w < 900 else int(w * 0.65)
    bright = luma[:, :search_x2] > 140.0

    # Restrict vertically to below header (~8%) and above control bar (~93%)
    sy1, sy2 = int(h * 0.08), int(h * 0.94)
    sub = bright[sy1:sy2, :]

    row_counts = sub.mean(axis=1)
    # Find largest contiguous vertical band with substantial bright slide pixels
    row_mask = row_counts > 0.25
    best_y1, best_y2 = 0, 0
    cur_start = None
    for y, flag in enumerate(row_mask):
        if flag and cur_start is None:
            cur_start = y
        elif not flag and cur_start is not None:
            if (y - cur_start) > (best_y2 - best_y1):
                best_y1, best_y2 = cur_start, y
            cur_start = None
    if cur_start is not None and (len(row_mask) - cur_start) > (best_y2 - best_y1):
        best_y1, best_y2 = cur_start, len(row_mask)

    if (best_y2 - best_y1) < int(h * 0.15):
        # Safe fallback: central 4:3 box in left half
        return trim_ppt_margins((int(w * 0.08), int(h * 0.35), int(search_x2 * 0.9), int(h * 0.72)))

    y1 = sy1 + best_y1
    y2 = sy1 + best_y2
    col_counts = bright[y1:y2, :].mean(axis=0)
    xs = np.where(col_counts > 0.25)[0]
    if xs.size < 20:
        return trim_ppt_margins((int(w * 0.08), y1, int(search_x2 * 0.9), y2))
    x1, x2 = int(xs[0]), int(xs[-1]) + 1
    return trim_ppt_margins((x1, y1, x2, y2))


def classify_dual_videos(
    img: Image.Image,
    video_boxes: list[tuple[dict[str, Any], tuple[int, int, int, int]]],
) -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None]:
    """Identify (ppt_box, camera_box) from CDP-reported visible `<video>` elements.

    PPT projector streams have higher luminance / lower edge saturation / flatter
    bright regions than classroom camera feeds.
    """
    valid = []
    max_nat_pixels = max(
        (int(meta.get("videoWidth", 0) or 0) * int(meta.get("videoHeight", 0) or 0) for meta, _ in video_boxes),
        default=0,
    )
    min_nat_pixels = min(
        (int(meta.get("videoWidth", 0) or 0) * int(meta.get("videoHeight", 0) or 0) for meta, _ in video_boxes if (meta.get("videoWidth", 0) or 0) > 0),
        default=0,
    )
    for meta, box in video_boxes:
        x1, y1, x2, y2 = box
        if (x2 - x1) < 120 or (y2 - y1) < 90:
            continue
        crop = img.crop(box).resize((160, 120), Image.Resampling.BILINEAR)
        arr = np.asarray(crop, dtype=np.float32)
        luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        bright_ratio = float((luma > 165.0).mean())
        mean_luma = float(luma.mean())
        area = (x2 - x1) * (y2 - y1)
        # Heuristic score favoring PPT slide capture (bright, clean background)
        # Aspect ratio closer to 4:3 also slightly favored
        aspect = (x2 - x1) / max(1.0, float(y2 - y1))
        four_three_bonus = 0.15 if abs(aspect - 1.333) < 0.12 else 0.0
        nat_pixels = int(meta.get("videoWidth", 0) or 0) * int(meta.get("videoHeight", 0) or 0)
        res_bonus = (
            0.20
            if (min_nat_pixels > 0 and max_nat_pixels >= 1.5 * min_nat_pixels and nat_pixels == max_nat_pixels)
            else 0.0
        )
        ppt_score = bright_ratio * 2.0 + (mean_luma / 255.0) * 0.5 + four_three_bonus + res_bonus
        valid.append((ppt_score, area, box, meta))

    if not valid:
        return None, None
    if len(valid) == 1:
        return valid[0][2], None

    valid.sort(key=lambda t: (t[0], t[1]), reverse=True)
    ppt_box = valid[0][2]
    cam_box = valid[1][2]
    return ppt_box, cam_box


def to_canonical_rgb(img: Image.Image) -> np.ndarray:
    """Resize RGB image to canonical 400x300 float32 array for scale-invariant metrics."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    if img.size != (CANONICAL_W, CANONICAL_H):
        img = img.resize((CANONICAL_W, CANONICAL_H), Image.Resampling.BILINEAR)
    return np.asarray(img, dtype=np.float32)


def classify_video_source(img: Image.Image, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify a video crop into direct_ppt / whiteboard_camera / dark_chalkboard / classroom_camera."""
    crop = img.convert("RGB").resize((160, 120), Image.Resampling.BILINEAR)
    arr = np.asarray(crop, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    chroma = arr.max(axis=2) - arr.min(axis=2)

    bright_ratio = float((luma > 165.0).mean())
    very_bright_ratio = float((luma > 225.0).mean())
    mean_luma = float(luma.mean())
    low_chroma_ratio = float((chroma < 20.0).mean())
    dark_board_ratio = float(
        ((luma >= 16.0) & (luma <= 115.0) & ((g - r) >= -8.0) & ((g - b) >= -10.0) & (chroma <= 65.0)).mean()
    )
    if dark_board_ratio >= 0.28 and bright_ratio < 0.35:
        return {"role": "dark_chalkboard", "confidence": round(min(0.95, dark_board_ratio + 0.2), 2)}
    if very_bright_ratio >= 0.45 and low_chroma_ratio >= 0.72:
        return {"role": "direct_ppt", "confidence": round(min(0.98, 0.5 + very_bright_ratio * 0.5), 2)}
    if bright_ratio >= 0.35 and mean_luma >= 120.0 and low_chroma_ratio >= 0.55:
        return {"role": "whiteboard_camera", "confidence": round(min(0.85, bright_ratio + 0.2), 2)}
    return {"role": "classroom_camera", "confidence": 0.6}


class DualVideoSourceTracker:
    """Applies hysteresis so transient speaker occlusion never flips PPT/camera role assignments."""

    def __init__(self, confirm_frames: int = 3):
        self.confirm_frames = max(1, int(confirm_frames))
        self.locked_roles: dict[int, str] = {}
        self._pending: dict[int, tuple[str, int]] = {}

    def update(self, stream_idx: int, role: str) -> str:
        cur = self.locked_roles.get(stream_idx)
        if cur is None:
            self.locked_roles[stream_idx] = role
            self._pending.pop(stream_idx, None)
            return role
        if role == cur:
            self._pending.pop(stream_idx, None)
            return cur
        p_role, count = self._pending.get(stream_idx, (role, 0))
        count = count + 1 if p_role == role else 1
        if count >= self.confirm_frames:
            self.locked_roles[stream_idx] = role
            self._pending.pop(stream_idx, None)
            return role
        self._pending[stream_idx] = (role, count)
        return cur


def compute_slide_metrics(
    img_a: Image.Image | np.ndarray,
    img_b: Image.Image | np.ndarray,
    block_size: int = BLOCK_SIZE,
    mask_osd: bool = False,
) -> dict[str, float]:
    """Compute Dual-Gate similarity metrics on canonical 400x300 RGB arrays.

    When `mask_osd=True`, ignores the top-right OSD clock corner and bottom watermark band
    for comparison only (saved PNG crops remain completely unmodified).
    """
    a = img_a if isinstance(img_a, np.ndarray) and img_a.shape == (CANONICAL_H, CANONICAL_W, 3) else to_canonical_rgb(img_a if isinstance(img_a, Image.Image) else Image.fromarray(img_a.astype(np.uint8)))
    b = img_b if isinstance(img_b, np.ndarray) and img_b.shape == (CANONICAL_H, CANONICAL_W, 3) else to_canonical_rgb(img_b if isinstance(img_b, Image.Image) else Image.fromarray(img_b.astype(np.uint8)))

    if mask_osd:
        a = a.copy()
        b = b.copy()
        # Mask top-right OSD clock and bottom copyright strip during scoring only
        ch = int(round(CANONICAL_H * 0.11))
        cx = int(round(CANONICAL_W * 0.60))
        by = int(round(CANONICAL_H * 0.91))
        a[:ch, cx:, :] = 0.0
        b[:ch, cx:, :] = 0.0
        a[by:, :, :] = 0.0
        b[by:, :, :] = 0.0

    diff = np.abs(a - b)
    mad = float(diff.mean())
    changed_px_t35 = int((diff.max(axis=2) > 35.0).sum())

    sat_a = a.max(axis=2) - a.min(axis=2)
    sat_b = b.max(axis=2) - b.min(axis=2)
    chroma_px_t40 = int((np.abs(sat_a - sat_b) > 40.0).sum())

    # Grayscale non-overlapping block SSIM
    ga = 0.299 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.114 * a[:, :, 2]
    gb = 0.299 * b[:, :, 0] + 0.587 * b[:, :, 1] + 0.114 * b[:, :, 2]
    h_trim = (ga.shape[0] // block_size) * block_size
    w_trim = (ga.shape[1] // block_size) * block_size
    ba = ga[:h_trim, :w_trim].reshape(h_trim // block_size, block_size, w_trim // block_size, block_size)
    bb = gb[:h_trim, :w_trim].reshape(h_trim // block_size, block_size, w_trim // block_size, block_size)

    mu_a = ba.mean(axis=(1, 3))
    mu_b = bb.mean(axis=(1, 3))
    var_a = ((ba - mu_a[:, None, :, None]) ** 2).mean(axis=(1, 3))
    var_b = ((bb - mu_b[:, None, :, None]) ** 2).mean(axis=(1, 3))
    cov = ((ba - mu_a[:, None, :, None]) * (bb - mu_b[:, None, :, None])).mean(axis=(1, 3))

    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    ssim_map = ((2.0 * mu_a * mu_b + c1) * (2.0 * cov + c2)) / (
        (mu_a ** 2 + mu_b ** 2 + c1) * (var_a + var_b + c2)
    )

    return {
        "mad": round(mad, 4),
        "ssim_mean": round(float(ssim_map.mean()), 5),
        "ssim_min": round(float(ssim_map.min()), 5),
        "changed_px_t35": changed_px_t35,
        "chroma_px_t40": chroma_px_t40,
    }


def classify_pair(
    metrics: dict[str, float],
    flip_ssim_max: float = 0.90,
    flip_mad_min: float = 5.0,
    ink_ssim_min: float = 0.70,
    ink_chroma_min: int = 40,
    ink_changed_min: int = 60,
) -> str:
    """Return one of: 'flip', 'ink_update', or 'same'."""
    if metrics["ssim_mean"] < flip_ssim_max or metrics["mad"] > flip_mad_min:
        return "flip"
    if metrics["ssim_min"] < ink_ssim_min and (
        metrics["chroma_px_t40"] >= ink_chroma_min
        or metrics["changed_px_t35"] >= ink_changed_min
    ):
        return "ink_update"
    return "same"


@dataclass
class SlideRecord:
    index: int
    path: str
    t_start: float
    t_end: float
    has_annotations: bool
    frame_count: int
    last_metrics: dict[str, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SlideDeduplicator:
    """Online Dual-Gate deduplicator that saves each slide cluster's final annotated state."""

    def __init__(
        self,
        out_dir: str | os.PathLike[str],
        ink_debounce_frames: int = 2,
    ):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.ink_debounce_frames = ink_debounce_frames

        self.records: list[SlideRecord] = []
        self._cur_index = 0
        self._cur_base_arr: np.ndarray | None = None
        self._cur_latest_arr: np.ndarray | None = None
        self._cur_latest_img: Image.Image | None = None
        self._cur_t_start = 0.0
        self._cur_t_end = 0.0
        self._cur_has_ann = False
        self._cur_frames = 0
        self._cur_last_metrics: dict[str, float] | None = None
        self._pending_ink_count = 0
        self._pending_ink_img: Image.Image | None = None
        self._pending_ink_arr: np.ndarray | None = None
        self._pending_ink_metrics: dict[str, float] | None = None

    def _promote_pending_ink(self) -> None:
        if self._pending_ink_img is not None and self._pending_ink_arr is not None:
            self._cur_latest_img = self._pending_ink_img
            self._cur_latest_arr = self._pending_ink_arr
            self._cur_has_ann = True
            self._cur_last_metrics = self._pending_ink_metrics
        self._pending_ink_count = 0
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_metrics = None

    def _flush_current(self) -> SlideRecord | None:
        self._promote_pending_ink()
        if self._cur_latest_img is None:
            return None
        self._cur_index += 1
        fname = f"slide_{self._cur_index:02d}.png"
        fpath = self.out_dir / fname
        self._cur_latest_img.save(fpath, format="PNG")
        rec = SlideRecord(
            index=self._cur_index,
            path=str(fpath),
            t_start=round(self._cur_t_start, 2),
            t_end=round(self._cur_t_end, 2),
            has_annotations=self._cur_has_ann,
            frame_count=self._cur_frames,
            last_metrics=self._cur_last_metrics,
        )
        self.records.append(rec)
        return rec

    def process_frame(self, slide_img: Image.Image, lecture_ts: float) -> str:
        """Ingest one full-res PPT crop. Returns event: 'init'|'flip'|'ink_update'|'ink_pending'|'same'."""
        arr = to_canonical_rgb(slide_img)
        if self._cur_latest_arr is None or self._cur_base_arr is None:
            self._cur_base_arr = arr
            self._cur_latest_arr = arr
            self._cur_latest_img = slide_img.copy()
            self._cur_t_start = lecture_ts
            self._cur_t_end = lecture_ts
            self._cur_has_ann = False
            self._cur_frames = 1
            self._pending_ink_count = 0
            self._pending_ink_img = None
            self._pending_ink_arr = None
            self._pending_ink_metrics = None
            return "init"

        # Compare against base slide for flip detection, and latest saved state for ink updates
        metrics_latest = compute_slide_metrics(self._cur_latest_arr, arr)
        verdict = classify_pair(metrics_latest)

        if verdict == "flip":
            # Also confirm it's a real flip vs the cluster's base image (prevents oscillation)
            metrics_base = compute_slide_metrics(self._cur_base_arr, arr)
            if classify_pair(metrics_base) == "flip":
                self._flush_current()
                self._cur_base_arr = arr
                self._cur_latest_arr = arr
                self._cur_latest_img = slide_img.copy()
                self._cur_t_start = lecture_ts
                self._cur_t_end = lecture_ts
                self._cur_has_ann = False
                self._cur_frames = 1
                self._cur_last_metrics = metrics_latest
                self._pending_ink_count = 0
                self._pending_ink_img = None
                self._pending_ink_arr = None
                self._pending_ink_metrics = None
                return "flip"
            verdict = classify_pair(metrics_base)

        self._cur_t_end = lecture_ts
        self._cur_frames += 1

        if verdict == "ink_update":
            # Keep pending candidate so 1-frame final annotations before a flip are never dropped
            self._pending_ink_count += 1
            self._pending_ink_img = slide_img.copy()
            self._pending_ink_arr = arr
            self._pending_ink_metrics = metrics_latest
            if self._pending_ink_count >= self.ink_debounce_frames:
                self._promote_pending_ink()
                return "ink_update"
            return "ink_pending"

        self._pending_ink_count = 0
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_metrics = None
        return "same"

    def finalize(self) -> list[SlideRecord]:
        self._flush_current()
        self._cur_latest_img = None
        self._cur_latest_arr = None
        self._cur_base_arr = None
        self._pending_ink_img = None
        self._pending_ink_arr = None
        return self.records
