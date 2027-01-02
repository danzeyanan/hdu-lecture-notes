"""Blackboard sub-ROI cropping, chalk-legibility enhancement, and stability tracking.

Pure PIL + NumPy (no OpenCV).
Designed for HDU classroom camera feeds where the chalkboard sits on the right
half beside the projection screen, avoiding the bottom copyright watermark bar.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

from vision.slide_dedup import CANONICAL_H, CANONICAL_W, _rgb_max_min, compute_slide_metrics, to_canonical_rgb


def _largest_true_run(mask: np.ndarray) -> tuple[int, int]:
    """Return (start, end_exclusive) of the longest contiguous True run."""
    best_s, best_e = 0, 0
    cur_s = None
    for i, val in enumerate(mask):
        if val and cur_s is None:
            cur_s = i
        elif not val and cur_s is not None:
            if (i - cur_s) > (best_e - best_s):
                best_s, best_e = cur_s, i
            cur_s = None
    if cur_s is not None and (len(mask) - cur_s) > (best_e - best_s):
        best_s, best_e = cur_s, len(mask)
    return best_s, best_e


def detect_blackboard_bbox(camera_img: Image.Image) -> tuple[int, int, int, int]:
    """Adaptively detect the dark green/charcoal chalkboard ROI in a camera frame.

    Excludes bright projection screens, grey classroom walls, and bottom
    watermark/desk margins, falling back safely to (0.42..0.98, 0.05..0.88).
    """
    w, h = camera_img.size
    fallback = (
        max(0, int(round(w * 0.42))),
        max(0, int(round(h * 0.09))),
        min(w, int(round(w * 0.98))),
        min(h, int(round(h * 0.88))),
    )
    if w < 100 or h < 80:
        return fallback

    sw, sh = 320, 180
    small = camera_img.convert("RGB").resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    mx, mn = _rgb_max_min(arr)
    chroma = mx - mn

    board_mask = (
        (luma >= 16.0)
        & (luma <= 115.0)
        & ((g - r) >= -8.0)
        & ((g - b) >= -10.0)
        & (chroma <= 65.0)
    )

    sy1 = int(round(sh * 0.08))
    sy2 = int(round(sh * 0.88))
    sub = board_mask[sy1:sy2, :]
    col_mask = sub.mean(axis=0) > 0.22
    # Bridge narrow dark gaps (e.g. lecturer standing on board edge in frame 0)
    # without bridging across a bright projection screen.
    col_luma = luma[sy1:sy2, :].mean(axis=0)
    max_gap = max(4, int(round(sw * 0.16)))
    true_cols = np.where(col_mask)[0]
    if true_cols.size >= 2:
        for i in range(len(true_cols) - 1):
            c1, c2 = int(true_cols[i]), int(true_cols[i + 1])
            gap = c2 - c1 - 1
            if 0 < gap <= max_gap and float(col_luma[c1 + 1 : c2].mean()) < 140.0:
                col_mask[c1 + 1 : c2] = True
    bx1, bx2 = _largest_true_run(col_mask)
    if bx2 <= bx1:
        return fallback

    row_mask = sub[:, bx1:bx2].mean(axis=1) > 0.30
    ry1, ry2 = _largest_true_run(row_mask)
    if ry2 <= ry1:
        return fallback
    by1 = sy1 + ry1
    by2 = sy1 + ry2

    # Mild 1% inward trim to suppress metal/wood frame glare
    pad_x = int(round((bx2 - bx1) * 0.01))
    pad_y = int(round((by2 - by1) * 0.01))
    bx1 += pad_x
    bx2 -= pad_x
    by1 += pad_y
    by2 -= pad_y

    x1 = max(0, int(round(bx1 * (w / float(sw)))))
    x2 = min(w, int(round(bx2 * (w / float(sw)))))
    y1 = max(int(round(h * 0.08)), int(round(by1 * (h / float(sh)))))
    y2 = min(int(round(h * 0.88)), int(round(by2 * (h / float(sh)))))

    if (
        (x2 - x1) < 0.26 * w
        or (y2 - y1) < 0.28 * h
        or ((x2 - x1) * (y2 - y1)) < 0.10 * w * h
    ):
        return fallback
    return (x1, y1, x2, y2)


def _median_u8_stack(arrays: list[np.ndarray]) -> np.ndarray:
    """Fast exact temporal median over uint8 RGB arrays using np.partition."""
    n = len(arrays)
    if n == 1:
        return arrays[0]
    stack = np.stack(arrays, axis=0)
    k = n // 2
    if n % 2 == 1:
        return np.partition(stack, k, axis=0)[k]
    part = np.partition(stack, (k - 1, k), axis=0)
    avg = (part[k - 1].astype(np.float32) + part[k].astype(np.float32)) * 0.5
    return np.clip(np.round(avg), 0, 255).astype(np.uint8)


def compute_temporal_median(frames: list[Image.Image]) -> Image.Image:
    """Compute pixelwise temporal median across frames to erase moving lecturer silhouettes."""
    if not frames:
        raise ValueError("compute_temporal_median requires at least one frame")
    if len(frames) == 1:
        return frames[0].convert("RGB").copy()
    target_size = frames[0].size
    arrays = []
    for im in frames:
        rgb = im.convert("RGB")
        if rgb.size != target_size:
            rgb = rgb.resize(target_size, Image.Resampling.BILINEAR)
        arrays.append(np.asarray(rgb, dtype=np.uint8))
    out = _median_u8_stack(arrays)
    return Image.fromarray(out, mode="RGB")


def is_whiteboard_frame(
    camera_img: Image.Image,
    crop_box: tuple[int, int, int, int],
) -> bool:
    """Return True for light-background dry-erase whiteboards with dark ink strokes."""
    cropped = camera_img.crop(crop_box)
    small = cropped.convert("RGB").resize((160, 100), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    luma = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    mx, mn = _rgb_max_min(arr)
    chroma = mx - mn
    light_bg = float(((luma >= 155.0) & (chroma <= 35.0)).mean())
    dark_ink = float((luma <= 105.0).mean())
    return light_bg >= 0.45 and 0.004 <= dark_ink <= 0.30


def is_chalkboard_frame(
    camera_img: Image.Image,
    crop_box: tuple[int, int, int, int],
) -> bool:
    """Return False for bright electronic smart-screen / blank wall frames (no chalkboard)."""
    cropped = camera_img.crop(crop_box)
    small = cropped.convert("RGB").resize((160, 100), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    mx, mn = _rgb_max_min(arr)
    chroma = mx - mn
    board_ratio = float(
        ((luma >= 16.0) & (luma <= 115.0) & ((g - r) >= -8.0) & ((g - b) >= -10.0) & (chroma <= 65.0)).mean()
    )
    bright_ratio = float((luma > 165.0).mean())
    if board_ratio < 0.12 and bright_ratio > 0.45:
        return False
    return True


def _detect_camera_pan(
    prev_thumb_rgb: np.ndarray,
    cur_thumb_rgb: np.ndarray,
    max_shift: int = 12,
) -> bool:
    """Detect global horizontal camera pan (PTZ tracking) via 1D column-profile correlation."""
    gp = 0.299 * prev_thumb_rgb[:, :, 0] + 0.587 * prev_thumb_rgb[:, :, 1] + 0.114 * prev_thumb_rgb[:, :, 2]
    gc = 0.299 * cur_thumb_rgb[:, :, 0] + 0.587 * cur_thumb_rgb[:, :, 1] + 0.114 * cur_thumb_rgb[:, :, 2]
    pp = gp.mean(axis=0)
    pc = gc.mean(axis=0)
    pp = pp - pp.mean()
    pc = pc - pc.mean()
    if float(pp.std()) < 1e-3 or float(pc.std()) < 1e-3:
        return False

    def corr_at(dx: int) -> float:
        if dx == 0:
            a, b = pp, pc
        elif dx > 0:
            a, b = pp[:-dx], pc[dx:]
        else:
            a, b = pp[-dx:], pc[:dx]
        sa, sb = float(a.std()), float(b.std())
        if sa < 1e-3 or sb < 1e-3:
            return 0.0
        return float(((a - a.mean()) * (b - b.mean())).mean() / (sa * sb))

    corr_0 = corr_at(0)
    best_dx = 0
    best_corr = corr_0
    for dx in range(-max_shift, max_shift + 1):
        if dx == 0:
            continue
        c = corr_at(dx)
        if c > best_corr:
            best_corr = c
            best_dx = dx
    return abs(best_dx) >= 2 and best_corr >= 0.80 and (best_corr - corr_0) >= 0.03


def crop_blackboard_roi(
    camera_img: Image.Image,
    x1_frac: float = 0.42,
    y1_frac: float = 0.09,
    x2_frac: float = 0.98,
    y2_frac: float = 0.88,
    adaptive: bool = True,
    box_override: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    """Crop the blackboard region from a classroom camera frame."""
    if box_override is not None:
        return camera_img.crop(box_override)
    is_default = (
        abs(x1_frac - 0.42) < 1e-6
        and abs(y1_frac - 0.09) < 1e-6
        and abs(x2_frac - 0.98) < 1e-6
        and abs(y2_frac - 0.88) < 1e-6
    )
    if adaptive and is_default:
        return camera_img.crop(detect_blackboard_bbox(camera_img))
    w, h = camera_img.size
    x1 = max(0, min(w - 1, int(round(w * x1_frac))))
    y1 = max(0, min(h - 1, int(round(h * y1_frac))))
    x2 = max(x1 + 1, min(w, int(round(w * x2_frac))))
    y2 = max(y1 + 1, min(h, int(round(h * y2_frac))))
    return camera_img.crop((x1, y1, x2, y2))


def enhance_blackboard_crop(
    bb_img: Image.Image,
    invert_to_white_bg: bool = False,
    upscale_min_width: int = 800,
) -> Image.Image:
    """Enhance faint white/yellow chalk on a dark green/black board using pure PIL+NumPy.

    Steps:
    1. Mild upscale if source blackboard crop is small (keeps strokes crisp).
    2. Illumination normalization via blurred background subtraction (high-pass),
       removing classroom spotlight/window glare across the board.
    3. Percentile contrast stretch (clip bottom 20% board noise, top 99.7% chalk).
    4. UnsharpMask to sharpen thin chalk subscripts.
    5. Optional invert to clean black-on-white for easier reading.
    """
    rgb = bb_img.convert("RGB")
    if rgb.width < upscale_min_width and rgb.width > 0:
        scale = min(2.5, upscale_min_width / float(rgb.width))
        rgb = rgb.resize(
            (int(round(rgb.width * scale)), int(round(rgb.height * scale))),
            Image.Resampling.BICUBIC,
        )

    gray_pil = rgb.convert("L")
    gray = np.asarray(gray_pil, dtype=np.float32)

    # Smooth local background estimate using box blur (handles uneven lighting)
    blur_radius = max(12, min(40, int(min(gray.shape) * 0.08)))
    bg = np.asarray(
        gray_pil.filter(ImageFilter.GaussianBlur(radius=blur_radius)),
        dtype=np.float32,
    )
    high_pass = gray - bg

    # Combine raw luminance + high-pass so both broad chalk fills and thin strokes survive
    lo_raw, hi_raw = np.percentile(gray, [5.0, 99.5])
    if hi_raw - lo_raw < 1.0:
        norm_raw = np.zeros_like(gray)
    else:
        norm_raw = np.clip((gray - lo_raw) / (hi_raw - lo_raw), 0.0, 1.0)

    lo_hp = float(np.percentile(high_pass, 35.0))
    hi_hp = float(np.percentile(high_pass, 99.7))
    if hi_hp - lo_hp < 1.0:
        norm_hp = np.zeros_like(high_pass)
    else:
        norm_hp = np.clip((high_pass - lo_hp) / (hi_hp - lo_hp), 0.0, 1.0)

    fused = np.clip(0.35 * norm_raw + 0.65 * norm_hp, 0.0, 1.0)
    # Slight gamma lift to pull faint chalk strokes out of dark board background
    fused = np.power(fused, 0.85)
    if invert_to_white_bg:
        fused = 1.0 - fused

    out_u8 = np.clip(np.round(fused * 255.0), 0, 255).astype(np.uint8)
    out_pil = Image.fromarray(out_u8, mode="L").filter(
        ImageFilter.UnsharpMask(radius=1.5, percent=160, threshold=2)
    )
    return out_pil.convert("RGB")


@dataclass
class BlackboardRecord:
    index: int
    raw_path: str
    enhanced_path: str
    lecture_ts: float
    trigger: str
    frames_merged: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BlackboardTracker:
    """Tracks blackboard scenes with adaptive ROI & temporal-median lecturer erasure."""

    def __init__(
        self,
        out_dir: str | os.PathLike[str],
        stability_mad_max: float = 3.5,
        stability_frames_req: int = 2,
        dedup_ssim_max: float = 0.92,
        median_window: int = 7,
        min_median_frames: int = 3,
        min_sample_interval_sec: float = 3.5,
        scene_change_ssim_min: float = 0.68,
        adaptive_roi: bool = True,
        skip_bright_screens: bool = True,
    ):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.stability_mad_max = stability_mad_max
        self.stability_frames_req = stability_frames_req
        self.dedup_ssim_max = dedup_ssim_max
        self.median_window = max(1, int(median_window))
        self.min_median_frames = max(1, int(min_median_frames))
        self.min_sample_interval_sec = float(min_sample_interval_sec)
        self.scene_change_ssim_min = float(scene_change_ssim_min)
        self.adaptive_roi = bool(adaptive_roi)
        self.skip_bright_screens = bool(skip_bright_screens)
        self._bright_skip_logged = False

        self.records: list[BlackboardRecord] = []
        self._index = 0
        self._prev_thumb: np.ndarray | None = None
        self._prev_median_thumb: np.ndarray | None = None
        self._stable_streak = 0
        self._scene_change_streak = 0
        self._last_stable_raw: Image.Image | None = None
        self._last_stable_ts: float = 0.0
        self._last_saved_raw: Image.Image | None = None
        self._last_saved_thumb_400: np.ndarray | None = None
        self._locked_bbox: tuple[int, int, int, int] | None = None
        self._locked_cam_size: tuple[int, int] | None = None
        self._scene_frames: list[tuple[float, Image.Image]] = []
        self._scene_thumbs_160: list[np.ndarray] = []
        self._scene_thumbs_400: list[np.ndarray] = []
        self._cached_median_key: tuple[int, ...] | None = None
        self._cached_median_img: Image.Image | None = None

    def _get_cached_median(self) -> Image.Image:
        """Compute temporal median once per unchanged `_scene_frames` snapshot."""
        key = tuple(id(im) for _, im in self._scene_frames)
        if self._cached_median_img is None or self._cached_median_key != key:
            self._cached_median_img = compute_temporal_median([im for _, im in self._scene_frames])
            self._cached_median_key = key
        return self._cached_median_img

    def _clear_scene(self) -> None:
        self._scene_frames = []
        self._scene_thumbs_160 = []
        self._scene_thumbs_400 = []
        self._prev_median_thumb = None
        self._stable_streak = 0
        self._scene_change_streak = 0
        self._cached_median_key = None
        self._cached_median_img = None

    def _maybe_save(
        self,
        raw_img: Image.Image,
        ts: float,
        trigger: str,
        frames_merged: int = 1,
    ) -> BlackboardRecord | None:
        if self._last_saved_raw is not None:
            metrics = compute_slide_metrics(self._last_saved_raw, raw_img)
            if metrics["ssim_mean"] >= self.dedup_ssim_max:
                return None

        self._index += 1
        raw_path = self.out_dir / f"bb_{self._index:02d}_raw.png"
        enh_path = self.out_dir / f"bb_{self._index:02d}_enhanced.png"
        raw_img.save(raw_path, format="PNG")
        enh_img = enhance_blackboard_crop(raw_img)
        enh_img.save(enh_path, format="PNG")

        self._last_saved_raw = raw_img.copy()
        self._last_saved_thumb_400 = to_canonical_rgb(raw_img).astype(np.uint8)
        rec = BlackboardRecord(
            index=self._index,
            raw_path=str(raw_path),
            enhanced_path=str(enh_path),
            lecture_ts=round(ts, 2),
            trigger=trigger,
            frames_merged=frames_merged,
        )
        self.records.append(rec)
        return rec

    def _flush_scene(self, trigger: str) -> BlackboardRecord | None:
        if len(self._scene_frames) >= self.min_median_frames:
            if self._last_saved_thumb_400 is not None and len(self._scene_thumbs_400) >= self.min_median_frames:
                med_400 = _median_u8_stack(self._scene_thumbs_400)
                if compute_slide_metrics(self._last_saved_thumb_400, med_400)["ssim_mean"] >= self.dedup_ssim_max:
                    return None
            med_img = self._get_cached_median()
            ts = self._scene_frames[-1][0]
            return self._maybe_save(
                med_img, ts, trigger=trigger, frames_merged=len(self._scene_frames)
            )
        if self._last_stable_raw is not None:
            return self._maybe_save(
                self._last_stable_raw,
                self._last_stable_ts,
                trigger=trigger,
                frames_merged=max(1, len(self._scene_frames)),
            )
        if self._scene_frames:
            ts, last_im = self._scene_frames[-1]
            return self._maybe_save(
                last_im, ts, trigger=trigger, frames_merged=len(self._scene_frames)
            )
        return None

    def process_frame(self, camera_img: Image.Image, lecture_ts: float) -> BlackboardRecord | None:
        """Ingest one classroom camera frame; use temporal median to remove lecturer occlusion."""
        if self.adaptive_roi:
            if self._locked_bbox is None or self._locked_cam_size != camera_img.size:
                self._locked_bbox = detect_blackboard_bbox(camera_img)
                self._locked_cam_size = camera_img.size
            active_box = self._locked_bbox
        else:
            w, h = camera_img.size
            active_box = (
                max(0, min(w - 1, int(round(w * 0.42)))),
                max(0, min(h - 1, int(round(h * 0.09)))),
                max(1, min(w, int(round(w * 0.98)))),
                max(1, min(h, int(round(h * 0.88)))),
            )

        if self.skip_bright_screens and not is_chalkboard_frame(camera_img, active_box):
            if not self._bright_skip_logged:
                self._bright_skip_logged = True
                print("[INFO] Blackboard tracker skipped bright electronic-screen frame (no chalkboard detected).", flush=True)
            return None

        bb_crop = crop_blackboard_roi(camera_img, box_override=active_box)

        if self._scene_frames:
            last_ts = self._scene_frames[-1][0]
            if 0.0 <= (lecture_ts - last_ts) < self.min_sample_interval_sec:
                return None

        thumb_160_u8 = np.asarray(
            bb_crop.convert("RGB").resize((160, 100), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        thumb = thumb_160_u8.astype(np.float32)
        thumb_400_u8 = np.asarray(
            bb_crop.convert("RGB").resize((CANONICAL_W, CANONICAL_H), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        if self._prev_thumb is not None:
            raw_mad = float(np.abs(thumb - self._prev_thumb).mean())
            if _detect_camera_pan(self._prev_thumb, thumb):
                self._clear_scene()
                self._prev_thumb = thumb
                self._last_stable_raw = bb_crop.copy()
                self._last_stable_ts = lecture_ts
                return None
        else:
            raw_mad = 0.0
        self._prev_thumb = thumb

        flushed: BlackboardRecord | None = None
        if len(self._scene_frames) >= self.min_median_frames:
            cur_med_400 = _median_u8_stack(self._scene_thumbs_400)
            m = compute_slide_metrics(cur_med_400, thumb_400_u8)
            if m["ssim_mean"] < self.scene_change_ssim_min:
                self._scene_change_streak += 1
                if self._scene_change_streak >= 2:
                    flushed = self._flush_scene(trigger="scene_change")
                    self._clear_scene()
            else:
                self._scene_change_streak = 0

        self._scene_frames.append((lecture_ts, bb_crop.copy()))
        self._scene_thumbs_160.append(thumb_160_u8)
        self._scene_thumbs_400.append(thumb_400_u8)
        if len(self._scene_frames) > self.median_window:
            self._scene_frames.pop(0)
            self._scene_thumbs_160.pop(0)
            self._scene_thumbs_400.pop(0)
        self._cached_median_key = None
        self._cached_median_img = None

        if len(self._scene_frames) >= self.min_median_frames:
            med_thumb = _median_u8_stack(self._scene_thumbs_160).astype(np.float32)
            self._last_stable_ts = lecture_ts
            if self._prev_median_thumb is not None:
                med_mad = float(np.abs(med_thumb - self._prev_median_thumb).mean())
                if med_mad < 2.5:
                    self._stable_streak += 1
                else:
                    self._stable_streak = 0
            else:
                self._stable_streak = 1
            self._prev_median_thumb = med_thumb

            if self._stable_streak >= self.stability_frames_req:
                if self._last_saved_thumb_400 is not None:
                    med_400 = _median_u8_stack(self._scene_thumbs_400)
                    if compute_slide_metrics(self._last_saved_thumb_400, med_400)["ssim_mean"] >= self.dedup_ssim_max:
                        return flushed
                med_img = self._get_cached_median()
                self._last_stable_raw = med_img
                saved = self._maybe_save(
                    med_img,
                    lecture_ts,
                    trigger="temporal_median",
                    frames_merged=len(self._scene_frames),
                )
                return saved or flushed
        else:
            if raw_mad < self.stability_mad_max:
                self._last_stable_raw = bb_crop.copy()
                self._last_stable_ts = lecture_ts

        return flushed

    def flush_on_slide_flip(self) -> BlackboardRecord | None:
        """Save the temporal-median blackboard frame right as a PPT slide flips."""
        return self._flush_scene(trigger="slide_flip")

    def finalize(self) -> list[BlackboardRecord]:
        self._flush_scene(trigger="final")
        return self.records
