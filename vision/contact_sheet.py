"""Contact-sheet grid builder (3x2 / 2x2 native-tile sheets with timestamp headers).

Inspired by `Rimagination/bili-note` contact-sheet review: cuts multimodal image
calls by 4x-6x while keeping tile width >= 380px so PDE subscripts remain legible
at `MediaResolution="high"`.
"""

from __future__ import annotations

import math
import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\consola.ttf",
]


def _load_font(size: int = 16) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for fp in FONT_CANDIDATES:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def format_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


def _trim_pillarbox(rgb: Image.Image) -> Image.Image:
    """Auto-trim uniform dark vertical sidebars (4:3 slides inside 16:9 frames)."""
    w, h = rgb.size
    if w < 320 or h < 200:
        return rgb
    y1 = int(h * 0.10)
    y2 = int(h * 0.90)
    band = np.asarray(rgb.crop((0, y1, w, y2)), dtype=np.float32)
    luma = 0.299 * band[:, :, 0] + 0.587 * band[:, :, 1] + 0.114 * band[:, :, 2]
    col_mean = luma.mean(axis=0)
    col_std = luma.std(axis=0)
    dark = (col_mean < 35.0) & (col_std < 18.0)

    x0 = 0
    while x0 < w and bool(dark[x0]):
        x0 += 1
    x1 = w
    while x1 > x0 and bool(dark[x1 - 1]):
        x1 -= 1

    removed = x0 + (w - x1)
    if removed >= int(round(0.12 * w)) and (x1 - x0) >= int(round(0.50 * w)):
        return rgb.crop((x0, 0, x1, h))
    return rgb


def build_contact_sheet_images(
    items: list[dict[str, Any]],
    *,
    cols: int = 3,
    rows: int = 2,
    min_tile_w: int = 400,
    max_tile_w: int = 540,
    header_h: int = 28,
    gap: int = 8,
    bg_color: tuple[int, int, int] = (20, 22, 26),
    trim_pillarbox: bool = True,
) -> list[Image.Image]:
    """Assemble image items (`{path, label}`) into crisp grid contact sheet PIL Images."""
    if not items:
        return []

    valid_items = [it for it in items if Path(it["path"]).is_file()]
    if not valid_items:
        return []

    per_sheet = max(1, cols * rows)
    font = _load_font(size=15)

    # Derive uniform tile dimensions preserving average (trimmed) aspect ratio
    aspects: list[float] = []
    nat_widths: list[int] = []
    for it in valid_items[:per_sheet]:
        with Image.open(it["path"]) as im:
            rgb = im.convert("RGB")
            if trim_pillarbox:
                rgb = _trim_pillarbox(rgb)
            aspects.append(rgb.width / max(1.0, float(rgb.height)))
            nat_widths.append(rgb.width)

    avg_aspect = sum(aspects) / len(aspects)
    target_w = max(min_tile_w, min(max_tile_w, max(nat_widths)))
    target_h = max(240, int(round(target_w / max(0.8, min(2.2, avg_aspect)))))

    num_sheets = math.ceil(len(valid_items) / per_sheet)

    def _render_one(s_idx: int) -> Image.Image:
        batch = valid_items[s_idx * per_sheet : (s_idx + 1) * per_sheet]
        actual_rows = math.ceil(len(batch) / cols)
        actual_cols = min(cols, len(batch)) if actual_rows == 1 else cols

        cell_w = target_w
        cell_h = target_h + header_h
        canvas_w = actual_cols * cell_w + (actual_cols + 1) * gap
        canvas_h = actual_rows * cell_h + (actual_rows + 1) * gap

        canvas = Image.new("RGB", (canvas_w, canvas_h), bg_color)
        draw = ImageDraw.Draw(canvas)

        for i, item in enumerate(batch):
            r = i // cols
            c = i % cols
            ox = gap + c * (cell_w + gap)
            oy = gap + r * (cell_h + gap)

            draw.rectangle([ox, oy, ox + cell_w, oy + header_h], fill=(32, 38, 48))
            label = str(item.get("label", f"#{s_idx * per_sheet + i + 1:02d}"))
            draw.text((ox + 8, oy + 5), label, fill=(240, 244, 250), font=font)

            with Image.open(item["path"]) as im:
                rgb = im.convert("RGB")
                if trim_pillarbox:
                    rgb = _trim_pillarbox(rgb)
                rgb.thumbnail((cell_w, target_h), Image.Resampling.LANCZOS)
                px = ox + (cell_w - rgb.width) // 2
                py = oy + header_h + (target_h - rgb.height) // 2
                draw.rectangle([ox, oy + header_h, ox + cell_w, oy + cell_h], fill=(10, 10, 12))
                canvas.paste(rgb, (px, py))
        return canvas

    if num_sheets <= 1:
        return [_render_one(0)]
    with ThreadPoolExecutor(max_workers=min(4, num_sheets)) as pool:
        return list(pool.map(_render_one, range(num_sheets)))


def build_contact_sheets(
    items: list[dict[str, Any]],
    out_dir: str | Path,
    prefix: str = "ppt_sheet",
    cols: int = 3,
    rows: int = 2,
    min_tile_w: int = 400,
    max_tile_w: int = 540,
    header_h: int = 28,
    gap: int = 8,
    bg_color: tuple[int, int, int] = (20, 22, 26),
    jpeg_quality: int | None = None,
    trim_pillarbox: bool = True,
) -> list[str]:
    """Assemble PNG items (`{path, label}`) into crisp grid contact sheets in parallel."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    images = build_contact_sheet_images(
        items,
        cols=cols,
        rows=rows,
        min_tile_w=min_tile_w,
        max_tile_w=max_tile_w,
        header_h=header_h,
        gap=gap,
        bg_color=bg_color,
        trim_pillarbox=trim_pillarbox,
    )
    if not images:
        return []

    def _save_one(pair: tuple[int, Image.Image]) -> str:
        s_idx, canvas = pair
        stem = f"{prefix}_{s_idx + 1:02d}"
        if jpeg_quality is not None:
            sheet_file = out_path / f"{stem}.jpg"
            canvas.save(sheet_file, format="JPEG", quality=jpeg_quality, subsampling=0)
        else:
            sheet_file = out_path / f"{stem}.png"
            canvas.save(sheet_file, format="PNG")
        return str(sheet_file)

    if len(images) <= 1:
        return [_save_one((0, images[0]))]
    with ThreadPoolExecutor(max_workers=min(4, len(images))) as pool:
        return list(pool.map(_save_one, enumerate(images)))


def save_sheets_pdf(
    images: list[Image.Image],
    out_dir: str | Path,
    stem: str,
    *,
    max_bytes: int = 9_800_000,
    resolution: float = 150.0,
    quality: int = 85,
) -> list[Path]:
    """Save contact sheet images into one PDF (splitting into parts if > max_bytes)."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    if not images:
        return []
    rgb_imgs = [im.convert("RGB") for im in images]

    def _write_pdf(target: Path, pages: list[Image.Image]) -> int:
        pages[0].save(
            target,
            format="PDF",
            save_all=True,
            append_images=pages[1:],
            resolution=resolution,
            quality=quality,
        )
        return target.stat().st_size

    single_pdf = out_path / f"{stem}.pdf"
    sz = _write_pdf(single_pdf, rgb_imgs)
    if sz <= max_bytes or len(rgb_imgs) <= 1:
        return [single_pdf]

    single_pdf.unlink(missing_ok=True)
    n_parts = max(2, math.ceil(sz / max(1.0, max_bytes * 0.90)))
    n_parts = min(n_parts, len(rgb_imgs))
    while n_parts <= len(rgb_imgs):
        chunks: list[list[Image.Image]] = []
        base, rem = divmod(len(rgb_imgs), n_parts)
        pos = 0
        for i in range(n_parts):
            take = base + (1 if i < rem else 0)
            if take > 0:
                chunks.append(rgb_imgs[pos : pos + take])
                pos += take
        written: list[Path] = []
        oversize = False
        for idx_p, pages in enumerate(chunks, 1):
            p_path = out_path / f"{stem}_part{idx_p:02d}.pdf"
            p_sz = _write_pdf(p_path, pages)
            written.append(p_path)
            if p_sz > max_bytes and len(pages) > 1:
                oversize = True
        if not oversize or n_parts >= len(rgb_imgs):
            return written
        for p in written:
            p.unlink(missing_ok=True)
        n_parts += 1
    return []


def filter_slides_for_sheets(
    slides: list[dict[str, Any]],
    run_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Non-destructive pure-NumPy slide filter for clean contact sheets & pack exports.

    1. Collapses contiguous video/chaos floods (>=6 short non-annotated slides) to 1 rep / 120s.
    2. Folds consecutive strict-subset progressive-step reveals into the final state.
    3. Drops near-identical revisits. Cited and annotated pages are protected throughout.
    Never mutates raw slide files or input dicts.
    """
    from core.audit import resolve_session_relpath
    from core.notes_linker import referenced_slide_indices
    from vision.slide_dedup import compute_slide_metrics, to_canonical_rgb

    cited = referenced_slide_indices(run_dir)

    def protected(slide: dict[str, Any]) -> bool:
        return bool(slide.get("has_annotations")) or int(slide.get("index", 0)) in cited

    raw_n = len(slides)
    if raw_n == 0:
        return [], {
            "raw": 0,
            "kept": 0,
            "video_collapsed": 0,
            "transient_dropped": 0,
            "step_folded": 0,
            "revisit_deduped": 0,
        }

    entries: list[tuple[dict[str, Any], Path]] = []
    for s in slides:
        resolved, _ = resolve_session_relpath(run_dir, str(s.get("path") or ""))
        if resolved is not None and resolved.is_file():
            entries.append((dict(s), resolved))

    if not entries:
        return [], {
            "raw": raw_n,
            "kept": 0,
            "video_collapsed": 0,
            "transient_dropped": 0,
            "step_folded": 0,
            "revisit_deduped": 0,
        }

    def _load_thumb(path: Path) -> np.ndarray:
        with Image.open(path) as im:
            return to_canonical_rgb(im)

    paths = [p for _, p in entries]
    if len(paths) > 8:
        with ThreadPoolExecutor(max_workers=4) as pool:
            thumbs = list(pool.map(_load_thumb, paths))
    else:
        thumbs = [_load_thumb(p) for p in paths]

    pairs: list[tuple[dict[str, Any], np.ndarray]] = [
        (entries[i][0], thumbs[i]) for i in range(len(entries))
    ]

    # Pass 1: Video/chaos flood collapse
    pass1: list[tuple[dict[str, Any], np.ndarray]] = []
    video_collapsed = 0
    i = 0
    n = len(pairs)
    while i < n:
        s0, _ = pairs[i]
        if protected(s0) or int(s0.get("frame_count") or 0) > 2:
            pass1.append(pairs[i])
            i += 1
            continue
        j = i + 1
        while j < n:
            sp = pairs[j - 1][0]
            sc = pairs[j][0]
            gap = float(sc.get("t_start") or 0.0) - float(sp.get("t_end") or sp.get("t_start") or 0.0)
            if not protected(sc) and int(sc.get("frame_count") or 0) <= 2 and gap <= 15.0:
                j += 1
            else:
                break
        run_len = j - i
        if run_len >= 6:
            flat_bgs: list[float] = []
            for _, arr in pairs[i:j]:
                row_med = np.median(arr, axis=1, keepdims=True)
                d = np.abs(arr - row_med)
                dmax = np.maximum(np.maximum(d[:, :, 0], d[:, :, 1]), d[:, :, 2])
                flat_bgs.append(float((dmax <= 25.0).mean()))
            low_bg_frac = sum(1 for fb in flat_bgs if fb < 0.45) / float(len(flat_bgs))
            consec_mads = [
                float(np.abs(pairs[k][1] - pairs[k - 1][1]).mean()) for k in range(i + 1, j)
            ]
            med_mad = float(statistics.median(consec_mads)) if consec_mads else 0.0
            if low_bg_frac >= 0.50 or med_mad >= 20.0:
                t_start = float(pairs[i][0].get("t_start") or 0.0)
                t_end = float(pairs[j - 1][0].get("t_end") or pairs[j - 1][0].get("t_start") or t_start)
                k_keep = max(1, min(4, int(round((t_end - t_start) / 120.0)) or 1))
                if k_keep == 1:
                    idxs = [run_len // 2]
                else:
                    idxs = sorted({int(round(m * (run_len - 1) / float(k_keep - 1))) for m in range(k_keep)})
                for rel_idx in idxs:
                    item_s, item_arr = pairs[i + rel_idx]
                    tagged = dict(item_s)
                    tagged["_sheet_tag"] = "视频/切换"
                    tagged["_video_rep"] = True
                    pass1.append((tagged, item_arr))
                video_collapsed += run_len - len(idxs)
                i = j
                continue
        pass1.extend(pairs[i:j])
        i = j

    # Pass 1.5: Drop <3s transient frames ONLY when visually confirmed as transition/blank/chrome/UI-overlay.
    from vision.slide_dedup import (
        analyze_frame_diff,
        is_black_transition_frame,
        is_desktop_or_editor_chrome,
        is_pillarboxed_slide,
    )

    transient_dropped = 0
    if len(pass1) >= 3:
        pass1_filtered: list[tuple[dict[str, Any], np.ndarray]] = []
        n1 = len(pass1)
        has_pillarbox = sum(1 for _, a in pass1 if is_pillarboxed_slide(a)) >= max(2, n1 // 3)

        def _is_settled(meta: dict[str, Any]) -> bool:
            fc_n = int(meta.get("frame_count") or 0)
            if fc_n >= 2:
                return True
            ts0 = meta.get("t_start")
            ts1 = meta.get("t_end")
            if ts0 is not None and ts1 is not None:
                return max(0.0, float(ts1) - float(ts0)) >= 8.0
            return False

        for k, (cur_s, cur_arr) in enumerate(pass1):
            ts0 = cur_s.get("t_start")
            ts1 = cur_s.get("t_end")
            has_ts = ts0 is not None and ts1 is not None
            if not has_ts or protected(cur_s) or cur_s.get("_video_rep"):
                pass1_filtered.append((cur_s, cur_arr))
                continue
            dwell = max(0.0, float(ts1) - float(ts0))
            fc = int(cur_s.get("frame_count") or 0)
            if dwell < 3.0 and fc <= 1:
                left_ok = k > 0 and _is_settled(pass1[k - 1][0])
                right_ok = (k + 1) < n1 and _is_settled(pass1[k + 1][0])
                if left_ok or right_ok:
                    is_visual_junk = (
                        is_black_transition_frame(cur_arr)
                        or is_desktop_or_editor_chrome(cur_arr, has_pillarbox_baseline=has_pillarbox)
                        or float(cur_arr.std()) < 12.0
                    )
                    if not is_visual_junk and left_ok:
                        is_visual_junk = bool(analyze_frame_diff(pass1[k - 1][1], cur_arr).get("is_ui_overlay"))
                    if not is_visual_junk and right_ok:
                        is_visual_junk = bool(analyze_frame_diff(pass1[k + 1][1], cur_arr).get("is_ui_overlay"))
                    if is_visual_junk:
                        transient_dropped += 1
                        continue
            pass1_filtered.append((cur_s, cur_arr))
        pass1 = pass1_filtered

    # Pass 2: Strict-subset progressive-step folding
    pass2: list[tuple[dict[str, Any], np.ndarray]] = []
    step_folded = 0
    for cur_s, arr_b in pass1:
        if not pass2:
            pass2.append((cur_s, arr_b))
            continue
        prev_s, arr_a = pass2[-1]
        if (
            prev_s.get("_video_rep")
            or cur_s.get("_video_rep")
            or protected(prev_s)
        ):
            pass2.append((cur_s, arr_b))
            continue

        bg_a = np.median(arr_a.reshape(-1, 3), axis=0)
        bg_b = np.median(arr_b.reshape(-1, 3), axis=0)
        bg_diff = float(np.abs(bg_a - bg_b).max())
        hdr_mad = float(np.abs(arr_a[:48] - arr_b[:48]).mean())
        if bg_diff <= 10.0 and hdr_mad <= 4.5:
            da_max = np.maximum(
                np.maximum(np.abs(arr_a[:, :, 0] - bg_a[0]), np.abs(arr_a[:, :, 1] - bg_a[1])),
                np.abs(arr_a[:, :, 2] - bg_a[2]),
            )
            bg_mask_a = da_max <= 25.0
            bg_frac_a = float(bg_mask_a.mean())
            if bg_frac_a >= 0.35:
                fg_a = ~bg_mask_a
                db_max = np.maximum(
                    np.maximum(np.abs(arr_b[:, :, 0] - bg_b[0]), np.abs(arr_b[:, :, 1] - bg_b[1])),
                    np.abs(arr_b[:, :, 2] - bg_b[2]),
                )
                fg_b = db_max > 25.0
                dab_max = np.maximum(
                    np.maximum(
                        np.abs(arr_a[:, :, 0] - arr_b[:, :, 0]),
                        np.abs(arr_a[:, :, 1] - arr_b[:, :, 1]),
                    ),
                    np.abs(arr_a[:, :, 2] - arr_b[:, :, 2]),
                )
                diff_ab = dab_max > 30.0
                erased_px = int((fg_a & (~fg_b) & diff_ab).sum())
                added_px = int(((~fg_a) & fg_b & diff_ab).sum())
                erased_fg_ratio = erased_px / float(max(1, int(fg_a.sum())))
                if (
                    erased_fg_ratio < 0.08
                    and added_px >= 600
                    and added_px >= 2.5 * max(1, erased_px)
                ):
                    merged = dict(cur_s)
                    merged["t_start"] = min(float(prev_s.get("t_start") or 0.0), float(cur_s.get("t_start") or 0.0))
                    pass2[-1] = (merged, arr_b)
                    step_folded += 1
                    continue
        pass2.append((cur_s, arr_b))

    # Pass 3: block means give a lower bound on pixel MAD (triangle inequality).
    # Avoid comparing all 400x300 pixels for obviously different pages.
    signatures = np.empty((len(pass2), 300), dtype=np.float32)
    kept: list[tuple[dict[str, Any], np.ndarray]] = []
    revisit_deduped = 0
    for cur_s, arr_b in pass2:
        is_dup = False
        h, w, _ = arr_b.shape
        sig = arr_b.reshape(10, h // 10, 10, w // 10, 3).mean(axis=(1, 3)).ravel()
        if kept and not protected(cur_s) and not cur_s.get("_video_rep"):
            lower_bounds = np.abs(signatures[:len(kept)] - sig).mean(axis=1)
            for index in np.flatnonzero(lower_bounds <= 3.501):
                _, arr_a = kept[index]
                fast_mad = float(np.abs(arr_a - arr_b).mean())
                if fast_mad <= 3.5:
                    m = compute_slide_metrics(arr_a, arr_b)
                    if m["ssim_mean"] >= 0.94 and m["mad"] <= 2.5:
                        is_dup = True
                        break
        if is_dup:
            revisit_deduped += 1
            continue
        signatures[len(kept)] = sig
        kept.append((cur_s, arr_b))

    kept_slides = [s for s, _ in kept]
    stats = {
        "raw": raw_n,
        "kept": len(kept_slides),
        "video_collapsed": video_collapsed,
        "transient_dropped": transient_dropped,
        "step_folded": step_folded,
        "revisit_deduped": revisit_deduped,
    }
    return kept_slides, stats


def _referenced_blackboard_indices(run_dir: Path) -> set[int]:
    """Collect cited blackboard indices from local notes.md and workspace notes/ (never opens note paths)."""
    import re

    from core.notes_linker import referenced_assets_for_course

    found: set[int] = set()
    session_dir = run_dir.parent.parent if run_dir.parent.name == "runs" else run_dir
    course_dir = session_dir.parent
    s_key = session_dir.name.upper()

    for local_md in (run_dir / "notes.md", session_dir / "notes.md"):
        if local_md.is_file() and not local_md.is_symlink():
            txt = local_md.read_text(encoding="utf-8-sig").replace("\\", "/")
            for x in re.findall(r"blackboard/bb_(\d+)(?:_enhanced|_raw)?\.png", txt, re.IGNORECASE):
                found.add(int(x))

    if course_dir.parent.name == "sessions":
        notes_dir = course_dir.parent.parent / "notes"
        if notes_dir.is_dir():
            refs = referenced_assets_for_course(notes_dir, course_dir, include_links=False)
            found.update(refs.get("blackboard", {}).get(s_key, set()))
    return found


def filter_blackboard_for_sheets(
    boards: list[dict[str, Any]],
    run_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Non-destructive pure-NumPy blackboard filter: drop blank boards and near-identical duplicates."""
    from core.audit import resolve_session_relpath
    from vision.slide_dedup import compute_slide_metrics, to_canonical_rgb

    raw_n = len(boards)
    if raw_n == 0:
        return [], {"raw": 0, "kept": 0, "blank_dropped": 0, "dup_dropped": 0}

    cited = _referenced_blackboard_indices(run_dir)

    def protected(b: dict[str, Any]) -> bool:
        return int(b.get("index", 0)) in cited

    entries: list[tuple[dict[str, Any], Path]] = []
    for b in boards:
        rel = str(b.get("enhanced_path") or b.get("path") or b.get("raw_path") or "")
        resolved, _ = resolve_session_relpath(run_dir, rel)
        if resolved is not None and resolved.is_file():
            entries.append((dict(b), resolved))

    if not entries:
        return [], {"raw": raw_n, "kept": 0, "blank_dropped": 0, "dup_dropped": 0}

    def _load_thumb(path: Path) -> np.ndarray:
        with Image.open(path) as im:
            return to_canonical_rgb(im)

    paths = [p for _, p in entries]
    if len(paths) > 8:
        with ThreadPoolExecutor(max_workers=4) as pool:
            thumbs = list(pool.map(_load_thumb, paths))
    else:
        thumbs = [_load_thumb(p) for p in paths]

    # Pass 1: Drop near-blank / empty boards (uniform background with negligible chalk/ink)
    pass1: list[tuple[dict[str, Any], np.ndarray]] = []
    blank_dropped = 0
    for (b_meta, _), arr in zip(entries, thumbs):
        if protected(b_meta):
            pass1.append((b_meta, arr))
            continue
        bg = np.median(arr.reshape(-1, 3), axis=0)
        d = np.abs(arr - bg)
        dist = np.maximum(np.maximum(d[:, :, 0], d[:, :, 1]), d[:, :, 2])
        fg_ratio = float((dist > 45.0).mean())
        p98 = float(np.percentile(dist, 98.0))
        if fg_ratio < 0.005 or p98 < 60.0:
            blank_dropped += 1
            continue
        pass1.append((b_meta, arr))

    # Pass 2: Dedup near-identical boards (triangle-inequality block-mean lower bound + masked SSIM/MAD)
    signatures = np.empty((len(pass1), 300), dtype=np.float32)
    kept: list[tuple[dict[str, Any], np.ndarray]] = []
    dup_dropped = 0
    for cur_b, arr_b in pass1:
        h, w, _ = arr_b.shape
        sig = arr_b.reshape(10, h // 10, 10, w // 10, 3).mean(axis=(1, 3)).ravel()
        is_dup = False
        if kept and not protected(cur_b):
            lower_bounds = np.abs(signatures[: len(kept)] - sig).mean(axis=1)
            for idx in np.flatnonzero(lower_bounds <= 5.501):
                _, arr_a = kept[idx]
                m = compute_slide_metrics(arr_a, arr_b, mask_osd=True)
                if m["ssim_mean"] >= 0.90 and m["mad"] <= 4.0:
                    is_dup = True
                    break
        if is_dup:
            dup_dropped += 1
            continue
        signatures[len(kept)] = sig
        kept.append((cur_b, arr_b))

    kept_boards = [b for b, _ in kept]
    return kept_boards, {
        "raw": raw_n,
        "kept": len(kept_boards),
        "blank_dropped": blank_dropped,
        "dup_dropped": dup_dropped,
    }


def build_overview(manifest: dict[str, Any], run: Path, out_dir: Path, name: str) -> str | None:
    """Sample one 4x3 index for navigation. Never replace the full sheets or original images."""
    from core.audit import resolve_session_relpath, select_representative_slides

    def spread(items: list, count: int) -> list:
        if count <= 0:
            return []
        if len(items) <= count:
            return items
        if count == 1:
            return [items[len(items) // 2]]
        return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]

    slides = manifest.get("slides") or []
    boards = manifest.get("blackboard") or []
    budget = 12 - min(2, len(boards))
    marked = [s for s in slides if s.get("has_annotations")]
    chosen = spread(marked, budget)
    if len(chosen) < budget:
        reps = select_representative_slides(manifest, max_non_cited=budget - len(chosen))
        keep = set(reps["kept_indices"])
        chosen = [s for s in slides if s["index"] in keep]

    items = []
    for s in chosen:
        path, _ = resolve_session_relpath(run, str(s.get("path") or ""))
        if path:
            ts = float(s["t_start"])
            label = f"{name}   P{s['index']:02d}   {format_mmss(ts)}" + ("   *" if s.get("has_annotations") else "")
            items.append({"path": path, "label": label, "time": ts})
    for b in spread(boards, 12 - len(items)):
        for key in ("enhanced_path", "raw_path"):
            path, _ = resolve_session_relpath(run, str(b.get(key) or ""))
            if path:
                ts = float(b["lecture_ts"])
                items.append({"path": path, "label": f"{name}   B{b['index']:02d}   {format_mmss(ts)}", "time": ts})
                break

    items.sort(key=lambda item: item["time"])
    paths = build_contact_sheets(items, out_dir, prefix=name, cols=4, rows=3, max_tile_w=440, jpeg_quality=86)
    return paths[0] if paths else None
