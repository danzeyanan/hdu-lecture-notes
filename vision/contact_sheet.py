"""Contact-sheet grid builder (3x2 / 2x2 native-tile sheets with timestamp headers).

Inspired by `Rimagination/bili-note` contact-sheet review: cuts multimodal image
calls by 4x-6x while keeping tile width >= 380px so PDE subscripts remain legible
at `MediaResolution="high"`.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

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
) -> list[str]:
    """Assemble PNG items (`{path, label}`) into crisp grid contact sheets."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    if not items:
        return []

    valid_items = [it for it in items if Path(it["path"]).is_file()]
    if not valid_items:
        return []

    per_sheet = max(1, cols * rows)
    font = _load_font(size=15)
    saved_sheets: list[str] = []

    # Derive uniform tile dimensions preserving average aspect ratio
    sample_imgs = [Image.open(it["path"]) for it in valid_items[:per_sheet]]
    aspects = [im.width / max(1.0, float(im.height)) for im in sample_imgs]
    nat_widths = [im.width for im in sample_imgs]
    for im in sample_imgs:
        im.close()

    avg_aspect = sum(aspects) / len(aspects)
    target_w = max(min_tile_w, min(max_tile_w, max(nat_widths)))
    target_h = max(240, int(round(target_w / max(0.8, min(2.2, avg_aspect)))))

    num_sheets = math.ceil(len(valid_items) / per_sheet)
    for s_idx in range(num_sheets):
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

            # Dark header strip
            draw.rectangle([ox, oy, ox + cell_w, oy + header_h], fill=(32, 38, 48))
            label = str(item.get("label", f"#{s_idx * per_sheet + i + 1:02d}"))
            draw.text((ox + 8, oy + 5), label, fill=(240, 244, 250), font=font)

            # Fit image inside (cell_w, target_h) preserving aspect ratio
            with Image.open(item["path"]) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((cell_w, target_h), Image.Resampling.LANCZOS)
                px = ox + (cell_w - rgb.width) // 2
                py = oy + header_h + (target_h - rgb.height) // 2
                draw.rectangle([ox, oy + header_h, ox + cell_w, oy + cell_h], fill=(10, 10, 12))
                canvas.paste(rgb, (px, py))

        sheet_file = out_path / f"{prefix}_{s_idx + 1:02d}.png"
        canvas.save(sheet_file, format="PNG")
        saved_sheets.append(str(sheet_file))

    return saved_sheets
