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
from dataclasses import asdict, dataclass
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


def _rgb_max_min(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Fast contiguous 3-channel RGB max/min avoiding slow ufunc.reduce on axis=2."""
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    return mx, mn


def classify_video_source(img: Image.Image, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify a video crop into direct_ppt / whiteboard_camera / dark_chalkboard / classroom_camera."""
    crop = img.convert("RGB").resize((160, 120), Image.Resampling.BILINEAR)
    arr = np.asarray(crop, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    mx, mn = _rgb_max_min(arr)
    chroma = mx - mn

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
    a = (
        img_a.astype(np.float32, copy=False)
        if isinstance(img_a, np.ndarray) and img_a.shape == (CANONICAL_H, CANONICAL_W, 3)
        else to_canonical_rgb(img_a if isinstance(img_a, Image.Image) else Image.fromarray(img_a.astype(np.uint8)))
    )
    b = (
        img_b.astype(np.float32, copy=False)
        if isinstance(img_b, np.ndarray) and img_b.shape == (CANONICAL_H, CANONICAL_W, 3)
        else to_canonical_rgb(img_b if isinstance(img_b, Image.Image) else Image.fromarray(img_b.astype(np.uint8)))
    )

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
    diff_max = np.maximum(np.maximum(diff[:, :, 0], diff[:, :, 1]), diff[:, :, 2])
    changed_px_t35 = int((diff_max > 35.0).sum())

    max_a, min_a = _rgb_max_min(a)
    max_b, min_b = _rgb_max_min(b)
    sat_a = max_a - min_a
    sat_b = max_b - min_b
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


def is_black_transition_frame(arr: np.ndarray) -> bool:
    """Return True for near-black fade/blank transition frames (mean<18 and p95<42)."""
    f = np.asarray(arr, dtype=np.float32)
    luma = 0.299 * f[:, :, 0] + 0.587 * f[:, :, 1] + 0.114 * f[:, :, 2]
    return bool(float(luma.mean()) < 18.0 and float(np.percentile(luma, 95.0)) < 42.0)


def is_pillarboxed_slide(arr: np.ndarray) -> bool:
    """Return True for fullscreen 4:3 slides pillarboxed with dark vertical sidebars."""
    f = np.asarray(arr, dtype=np.float32)
    luma = 0.299 * f[:, :, 0] + 0.587 * f[:, :, 1] + 0.114 * f[:, :, 2]
    left_luma = float(luma[:, :35].mean())
    right_luma = float(luma[:, -35:].mean())
    center_luma = float(luma[:, 55:345].mean())
    return bool(left_luma < 45.0 and right_luma < 45.0 and center_luma > 75.0)


def is_desktop_or_editor_chrome(arr: np.ndarray, *, has_pillarbox_baseline: bool = False) -> bool:
    """Detect transient Windows desktop / WPS edit-mode frames during a pillarboxed slideshow."""
    if not has_pillarbox_baseline:
        return False
    f = np.asarray(arr, dtype=np.float32)
    left_s = f[:, :35, :]
    right_s = f[:, -35:, :]
    left_luma = float((0.299 * left_s[:, :, 0] + 0.587 * left_s[:, :, 1] + 0.114 * left_s[:, :, 2]).mean())
    right_luma = float((0.299 * right_s[:, :, 0] + 0.587 * right_s[:, :, 1] + 0.114 * right_s[:, :, 2]).mean())
    if left_luma <= 70.0 and right_luma <= 70.0:
        return False
    bot_f = f[289:, :, :]
    bot_strip_luma = 0.299 * bot_f[:, :, 0] + 0.587 * bot_f[:, :, 1] + 0.114 * bot_f[:, :, 2]
    bot_side_luma = float(np.concatenate([bot_strip_luma[:, :35], bot_strip_luma[:, -35:]], axis=1).mean())
    bot_mid_luma = float(bot_strip_luma[:, 40:360].mean())
    bot_std = float(bot_strip_luma.std())
    bot_mx, bot_mn = _rgb_max_min(bot_f)
    bot_sat = float((bot_mx - bot_mn).mean())
    return bool(bot_side_luma >= 45.0 and 30.0 <= bot_mid_luma <= 145.0 and bot_std < 28.0 and bot_sat < 35.0)


def analyze_frame_diff(base_arr: np.ndarray, cand_arr: np.ndarray) -> dict[str, Any]:
    """Classify local changes between `base_arr` and `cand_arr` as UI overlay vs genuine pen ink."""
    base_f = np.asarray(base_arr, dtype=np.float32)
    cand_f = np.asarray(cand_arr, dtype=np.float32)
    diff = np.abs(cand_f - base_f)
    diff_max = np.maximum(np.maximum(diff[:, :, 0], diff[:, :, 1]), diff[:, :, 2])
    changed = diff_max > 25.0
    changed_px = int(changed.sum())
    h, w = changed.shape
    total_px = float(h * w)
    if changed_px == 0:
        return {
            "changed_px": 0,
            "is_ui_overlay": False,
            "is_genuine_pen_ink": False,
            "vivid_ink_px": 0,
            "has_cooccurring_toolbar": False,
            "erased_ratio": 0.0,
            "brightened_ratio": 0.0,
            "overlay_reason": None,
        }

    # Edge toolbar / taskbar strip check (top 6% or bottom 8%)
    top_h = max(1, int(round(h * 0.06)))
    bot_y = int(round(h * 0.92))
    edge_top_px = int(changed[:top_h, :].sum())
    edge_bot_px = int(changed[bot_y:, :].sum())
    edge_px = edge_top_px + edge_bot_px
    has_cooccurring_toolbar = bool(edge_bot_px >= 40 or edge_top_px >= 40)
    if changed_px >= 25 and (edge_px / float(changed_px)) >= 0.85:
        return {
            "changed_px": changed_px,
            "is_ui_overlay": True,
            "is_genuine_pen_ink": False,
            "vivid_ink_px": 0,
            "has_cooccurring_toolbar": True,
            "erased_ratio": 0.0,
            "brightened_ratio": 0.0,
            "overlay_reason": "edge_toolbar",
        }

    # Exclude edge toolbar pixels when analyzing body overlays so an L-shaped union
    # (hover toolbar + popup menu) does not dilute popup menu bounding-box metrics.
    body_changed = changed.copy()
    body_changed[:top_h, :] = False
    body_changed[bot_y:, :] = False
    mask = body_changed if int(body_changed.sum()) >= 25 else changed
    mask_px = int(mask.sum())

    # Vivid pen/highlighter ink check (high chroma AND strong chroma gain)
    b_mx, b_mn = _rgb_max_min(base_f)
    c_mx, c_mn = _rgb_max_min(cand_f)
    sat_base = b_mx - b_mn
    sat_cand = c_mx - c_mn
    vivid_mask = mask & (sat_cand >= 65.0) & ((sat_cand - sat_base) >= 40.0)
    vivid_ink_px = int(vivid_mask.sum())
    vivid_ratio = vivid_ink_px / float(max(1, mask_px))

    # Neutral / low-chroma floating popup menu / dialog box / context menu check
    low_chroma_changed = int((mask & (sat_cand < 45.0)).sum())
    low_chroma_ratio = low_chroma_changed / float(max(1, mask_px))
    ys, xs = np.where(mask)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    bw = x1 - x0
    bh = y1 - y0
    bbox_area = float(max(1, bw * bh))
    fill_ratio = mask_px / bbox_area
    # Also measure soft delta (>10) inside bbox to catch light-gray/white floating menus on white slides
    soft_changed_bbox = int((diff_max[y0:y1, x0:x1] > 10.0).sum())
    fill_ratio_soft = soft_changed_bbox / bbox_area
    area_frac = bbox_area / total_px

    # Calculate luminance & erasure features of changed pixels
    cand_luma = 0.299 * cand_f[:, :, 0] + 0.587 * cand_f[:, :, 1] + 0.114 * cand_f[:, :, 2]
    dark_overlay_ratio = float((cand_luma[mask] < 120.0).mean())
    base_luma = 0.299 * base_f[:, :, 0] + 0.587 * base_f[:, :, 1] + 0.114 * base_f[:, :, 2]
    mean_drop = float((base_luma[mask] - cand_luma[mask]).mean())
    cand_std = float(cand_luma[mask].std())
    erased_dark_px = int((mask & (base_luma < 145.0) & (cand_luma > 180.0) & ((cand_luma - base_luma) >= 35.0)).sum())
    erased_ratio = erased_dark_px / float(max(1, mask_px))
    brightened_px = int((mask & ((cand_luma - base_luma) >= 25.0)).sum())
    brightened_ratio = brightened_px / float(max(1, mask_px))
    bbox_bright_neutral = float(((cand_luma[y0:y1, x0:x1] > 175.0) & (sat_cand[y0:y1, x0:x1] < 35.0)).mean())

    touches_edge = bool(x0 <= 3 or x1 >= w - 3 or y0 <= 3 or y1 >= h - 3)

    is_ui_overlay = False
    overlay_reason: str | None = None
    # Floating context menu / control panel: dense neutral rectangle or toolbar-spawned white popup
    if vivid_ratio < 0.25:
        if area_frac >= 0.01 and area_frac <= 0.45 and fill_ratio >= 0.48 and low_chroma_ratio >= 0.65:
            # Solid neutral box (e.g. white/gray menu or dark popup)
            if cand_std < 55.0 or dark_overlay_ratio >= 0.45 or mean_drop >= 25.0 or touches_edge:
                is_ui_overlay = True
                overlay_reason = "floating_menu_box"
        elif area_frac >= 0.015 and area_frac <= 0.45 and fill_ratio_soft >= 0.80 and low_chroma_ratio >= 0.85:
            # Light-gray floating popup / context menu on white slide background
            is_ui_overlay = True
            overlay_reason = "light_menu_box"
        elif touches_edge and area_frac >= 0.008 and area_frac <= 0.35 and fill_ratio >= 0.42 and low_chroma_ratio >= 0.72:
            is_ui_overlay = True
            overlay_reason = "edge_popup_panel"
        elif dark_overlay_ratio >= 0.65 and fill_ratio >= 0.52 and area_frac >= 0.012 and low_chroma_ratio >= 0.75:
            is_ui_overlay = True
            overlay_reason = "dark_ui_overlay"
        elif has_cooccurring_toolbar and area_frac <= 0.35 and low_chroma_ratio >= 0.70 and (
            fill_ratio_soft >= 0.45 or bbox_bright_neutral >= 0.55 or erased_ratio >= 0.08 or brightened_ratio >= 0.20
        ):
            is_ui_overlay = True
            overlay_reason = "toolbar_spawned_menu"
        elif 0.008 <= area_frac <= 0.35 and low_chroma_ratio >= 0.75 and bbox_bright_neutral >= 0.60 and (
            erased_ratio >= 0.15 or (brightened_ratio >= 0.30 and fill_ratio_soft >= 0.55)
        ):
            is_ui_overlay = True
            overlay_reason = "white_menu_occlusion"

    is_genuine_pen_ink = bool((not is_ui_overlay) and vivid_ink_px >= 35 and vivid_ratio >= 0.22)
    return {
        "changed_px": changed_px,
        "is_ui_overlay": is_ui_overlay,
        "is_genuine_pen_ink": is_genuine_pen_ink,
        "vivid_ink_px": vivid_ink_px,
        "fill_ratio": round(fill_ratio, 3),
        "fill_ratio_soft": round(fill_ratio_soft, 3),
        "area_frac": round(area_frac, 4),
        "low_chroma_ratio": round(low_chroma_ratio, 3),
        "has_cooccurring_toolbar": has_cooccurring_toolbar,
        "erased_ratio": round(erased_ratio, 3),
        "brightened_ratio": round(brightened_ratio, 3),
        "overlay_reason": overlay_reason,
    }


@dataclass
class SlideRecord:
    index: int
    path: str
    t_start: float
    t_end: float
    has_annotations: bool
    frame_count: int
    last_metrics: dict[str, float] | None = None
    overlay_rejected: int = 0
    selected_kind: str = "clean"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SlideDeduplicator:
    """Online Dual-Gate deduplicator keeping separate clean & genuine-ink candidates per slide."""

    def __init__(
        self,
        out_dir: str | os.PathLike[str],
        ink_debounce_frames: int = 2,
        defer_save: bool = False,
    ):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.ink_debounce_frames = ink_debounce_frames
        self.defer_save = bool(defer_save)

        self.records: list[SlideRecord] = []
        self.winning_frame_ids: dict[int, int] = {}
        self._cur_index = 0
        self._cur_base_arr: np.ndarray | None = None
        self._cur_clean_arr: np.ndarray | None = None
        self._cur_clean_img: Image.Image | None = None
        self._cur_clean_id: int | None = None
        self._cur_latest_arr: np.ndarray | None = None
        self._cur_latest_img: Image.Image | None = None
        self._cur_latest_id: int | None = None
        self._cur_t_start = 0.0
        self._cur_t_end = 0.0
        self._cur_has_ann = False
        self._cur_frames = 0
        self._cur_overlay_rejected = 0
        self._cur_last_metrics: dict[str, float] | None = None
        self._pending_ink_count = 0
        self._pending_ink_img: Image.Image | None = None
        self._pending_ink_arr: np.ndarray | None = None
        self._pending_ink_id: int | None = None
        self._pending_ink_metrics: dict[str, float] | None = None
        self._pillarbox_slides_seen = 0
        self._pending_chrome_frames: list[tuple[Image.Image | np.ndarray, float, int | None]] = []
        self._bypass_chrome_filter = False

    def _promote_pending_ink(self) -> None:
        if (self._pending_ink_img is not None or self.defer_save) and self._pending_ink_arr is not None:
            self._cur_latest_img = self._pending_ink_img
            self._cur_latest_arr = self._pending_ink_arr
            self._cur_latest_id = self._pending_ink_id
            self._cur_has_ann = True
            self._cur_last_metrics = self._pending_ink_metrics
        self._pending_ink_count = 0
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_id = None
        self._pending_ink_metrics = None

    def _flush_current(self) -> SlideRecord | None:
        self._promote_pending_ink()
        if self._cur_base_arr is None and self._cur_clean_img is None and self._cur_latest_img is None:
            return None
        chosen_img = self._cur_latest_img if self._cur_has_ann else (self._cur_clean_img or self._cur_latest_img)
        if not self.defer_save and chosen_img is None:
            return None
        chosen_id = self._cur_latest_id if self._cur_has_ann else (
            self._cur_clean_id if self._cur_clean_id is not None else self._cur_latest_id
        )
        self._cur_index += 1
        fname = f"slide_{self._cur_index:02d}.png"
        fpath = self.out_dir / fname
        if not self.defer_save and chosen_img is not None:
            chosen_img.save(fpath, format="PNG")
        if chosen_id is not None:
            self.winning_frame_ids[self._cur_index] = chosen_id
        rec = SlideRecord(
            index=self._cur_index,
            path=str(fpath),
            t_start=round(self._cur_t_start, 2),
            t_end=round(self._cur_t_end, 2),
            has_annotations=self._cur_has_ann,
            frame_count=self._cur_frames,
            last_metrics=self._cur_last_metrics,
            overlay_rejected=self._cur_overlay_rejected,
            selected_kind="ink" if self._cur_has_ann else "clean",
        )
        if self._cur_frames >= 2 and self._cur_base_arr is not None and is_pillarboxed_slide(self._cur_base_arr):
            self._pillarbox_slides_seen += 1
        self.records.append(rec)
        return rec

    def _reset_cluster(
        self,
        slide_img: Image.Image | np.ndarray,
        arr: np.ndarray,
        lecture_ts: float,
        metrics: dict[str, float] | None = None,
        frame_id: int | None = None,
    ) -> None:
        self._cur_base_arr = arr
        self._cur_clean_arr = arr
        self._cur_clean_img = None if self.defer_save else slide_img.copy()  # type: ignore[union-attr]
        self._cur_clean_id = frame_id
        self._cur_latest_arr = arr
        self._cur_latest_img = self._cur_clean_img
        self._cur_latest_id = frame_id
        self._cur_t_start = lecture_ts
        self._cur_t_end = lecture_ts
        self._cur_has_ann = False
        self._cur_frames = 1
        self._cur_overlay_rejected = 0
        self._cur_last_metrics = metrics
        self._pending_ink_count = 0
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_id = None
        self._pending_ink_metrics = None

    def process_frame(
        self,
        slide_img: Image.Image | np.ndarray,
        lecture_ts: float,
        *,
        frame_id: int | None = None,
    ) -> str:
        """Ingest one PPT crop (or canonical 400x300 ndarray). Returns event string."""
        if isinstance(slide_img, np.ndarray) and slide_img.shape == (CANONICAL_H, CANONICAL_W, 3):
            arr = slide_img.astype(np.float32, copy=False)
        else:
            arr = to_canonical_rgb(slide_img)  # type: ignore[arg-type]
        if is_black_transition_frame(arr):
            if self._cur_latest_arr is not None:
                self._cur_t_end = max(self._cur_t_end, lecture_ts)
            return "black_ignored"

        if (
            not self._bypass_chrome_filter
            and self._pillarbox_slides_seen >= 2
            and is_desktop_or_editor_chrome(arr, has_pillarbox_baseline=True)
        ):
            cached_payload: Image.Image | np.ndarray = arr if self.defer_save else slide_img.copy()  # type: ignore[union-attr]
            self._pending_chrome_frames.append((cached_payload, lecture_ts, frame_id))
            if len(self._pending_chrome_frames) <= 4:
                return "ui_chrome_ignored"
            buffered = self._pending_chrome_frames
            self._pending_chrome_frames = []
            self._bypass_chrome_filter = True
            last_ev = "same"
            try:
                for b_img, b_ts, b_fid in buffered:
                    last_ev = self.process_frame(b_img, b_ts, frame_id=b_fid)
            finally:
                self._bypass_chrome_filter = False
            return last_ev

        if not self._bypass_chrome_filter and self._pending_chrome_frames:
            self._pending_chrome_frames.clear()

        if self._cur_latest_arr is None or self._cur_base_arr is None:
            self._reset_cluster(slide_img, arr, lecture_ts, frame_id=frame_id)
            return "init"

        # Compare against clean/latest state; check flip against cluster base to avoid oscillation
        ref_arr = self._cur_latest_arr if self._cur_has_ann else (self._cur_clean_arr if self._cur_clean_arr is not None else self._cur_latest_arr)
        metrics_latest = compute_slide_metrics(ref_arr, arr)
        verdict = classify_pair(metrics_latest)

        if verdict == "flip":
            metrics_base = compute_slide_metrics(self._cur_base_arr, arr)
            base_verdict = classify_pair(metrics_base)
            if base_verdict == "flip":
                self._flush_current()
                self._reset_cluster(slide_img, arr, lecture_ts, metrics=metrics_latest, frame_id=frame_id)
                return "flip"
            verdict = base_verdict
            metrics_latest = metrics_base

        self._cur_t_end = lecture_ts
        self._cur_frames += 1

        if verdict == "ink_update":
            diff_info = analyze_frame_diff(self._cur_clean_arr if self._cur_clean_arr is not None else self._cur_base_arr, arr)
            if diff_info["is_ui_overlay"]:
                # Reject floating menus/toolbars: never overwrite clean candidate or mark has_annotations!
                self._cur_overlay_rejected += 1
                self._pending_ink_count = 0
                self._pending_ink_img = None
                self._pending_ink_arr = None
                self._pending_ink_id = None
                self._pending_ink_metrics = None
                return "overlay_ignored"

            if diff_info["is_genuine_pen_ink"]:
                # Keep pending candidate so 1-frame final annotations before a flip are never dropped
                self._pending_ink_count += 1
                self._pending_ink_img = None if self.defer_save else slide_img.copy()  # type: ignore[union-attr]
                self._pending_ink_arr = arr
                self._pending_ink_id = frame_id
                self._pending_ink_metrics = metrics_latest
                if self._pending_ink_count >= self.ink_debounce_frames:
                    self._promote_pending_ink()
                    return "ink_update"
                return "ink_pending"

            # Non-ink, non-overlay local update (e.g. progressive diagram/formula step reveal).
            # Guard clean slide against ambiguous toolbar/brightening frames that erase slide content.
            if (
                diff_info["has_cooccurring_toolbar"]
                or diff_info["erased_ratio"] >= 0.10
                or diff_info["brightened_ratio"] >= 0.35
            ):
                self._cur_overlay_rejected += 1
                self._pending_ink_count = 0
                self._pending_ink_img = None
                self._pending_ink_arr = None
                self._pending_ink_id = None
                self._pending_ink_metrics = None
                return "overlay_ignored"
            if not self._cur_has_ann:
                self._cur_clean_img = None if self.defer_save else slide_img.copy()  # type: ignore[union-attr]
                self._cur_clean_arr = arr
                self._cur_clean_id = frame_id
                self._cur_latest_img = self._cur_clean_img
                self._cur_latest_arr = arr
                self._cur_latest_id = frame_id
                self._cur_last_metrics = metrics_latest
            self._pending_ink_count = 0
            self._pending_ink_img = None
            self._pending_ink_arr = None
            self._pending_ink_id = None
            self._pending_ink_metrics = None
            return "same"

        self._pending_ink_count = 0
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_id = None
        self._pending_ink_metrics = None
        return "same"

    def finalize(self) -> list[SlideRecord]:
        self._flush_current()
        self._cur_clean_img = None
        self._cur_clean_arr = None
        self._cur_clean_id = None
        self._cur_latest_img = None
        self._cur_latest_arr = None
        self._cur_latest_id = None
        self._cur_base_arr = None
        self._pending_ink_img = None
        self._pending_ink_arr = None
        self._pending_ink_id = None
        self._pending_chrome_frames.clear()
        return self.records
