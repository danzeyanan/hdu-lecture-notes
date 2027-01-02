"""Build upload batches of lecture audio and contact sheets."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from core.audit import (
    _discover_session_names,
    probe_audio_fast,
    resolve_audio_path,
    resolve_session_relpath,
    select_representative_slides,
)
from core.notes_linker import referenced_slide_indices
from core.timeline import build_timeline, format_mmss, load_session_manifest

DEFAULT_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent / "skill" / "hdu-lecture-notes" / "references" / "gemini_prompts.md"
)
DEFAULT_MAX_FILE_BYTES = 9_800_000


def _session_num_from_name(name: str) -> int | None:
    m = re.match(r"^S(\d+)$", name.strip(), flags=re.IGNORECASE)
    return int(m.group(1)) if m else None


def _build_atempo_chain(speed: float) -> str:
    """Build ffmpeg `atempo` chain to normalize playback rate back to 1.0x."""
    factor = 1.0 / max(0.1, float(speed))
    parts: list[str] = []
    while factor < 0.5 - 1e-6:
        parts.append("atempo=0.5")
        factor /= 0.5
    while factor > 2.0 + 1e-6:
        parts.append("atempo=2.0")
        factor /= 2.0
    parts.append(f"atempo={factor:.4f}")
    return ",".join(parts)


def _parse_bitrate_bps(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(k|kbps|m|mbps|bps)?$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or ""
    if unit in ("k", "kbps"):
        return val * 1000.0
    if unit in ("m", "mbps"):
        return val * 1_000_000.0
    return val


def _is_silent(manifest: dict[str, Any]) -> bool:
    # A loopback silence_alert can be triggered by just one quiet interval.
    peak = (manifest.get("audio") or {}).get("max_rms")
    return peak is not None and float(peak) < 20.0


def _session_health_flags(manifest: dict[str, Any], audio_path: Path | None) -> list[str]:
    flags: list[str] = []
    audio_info = manifest.get("audio") or {}
    audio_sec = float(audio_info.get("audio_sec") or 0.0)
    silence_alert = bool(audio_info.get("silence_alert"))
    slides = manifest.get("slides") or []
    dur = float(manifest.get("duration") or manifest.get("lecture_duration_sec") or 0.0)
    cap_status = str(manifest.get("capture_status") or "")
    stop_reason = str(manifest.get("stop_reason") or "")

    if stop_reason == "empty_room_skipped":
        flags.append("空教室已跳过")
        return flags
    if cap_status == "failed":
        flags.append("采集标记失败")
    if audio_path is None or _is_silent(manifest):
        flags.append("静音/无有效音频，仅据PPT整理")
    elif silence_alert:
        flags.append("录音有静音告警，已保留音频")
    elif 0 < audio_sec < 5.0:
        flags.append("录音过短，请复核")
    if len(slides) <= 2 and dur > 600.0:
        flags.append(f"疑似空教室或单页异常（仅 {len(slides)} 页 PPT）")

    src_audio_dur = audio_info.get("source_audio_duration_s")
    if src_audio_dur is None:
        src_audio_dur = (manifest.get("media_timing") or {}).get("source_audio_duration_s")
    if src_audio_dur is not None and audio_sec > 0:
        drift = abs(float(src_audio_dur) - audio_sec)
        if drift > 2.0:
            flags.append(f"音画时长尾差 {drift:.1f}s")
    return flags


def _is_empty_session(manifest: dict[str, Any]) -> bool:
    if str(manifest.get("stop_reason") or "") == "empty_room_skipped":
        return True
    slides = manifest.get("slides") or []
    dur = float(
        manifest.get("duration")
        or manifest.get("lecture_duration_sec")
        or (manifest.get("media_timing") or {}).get("source_video_duration_s")
        or 0.0
    )
    return len(slides) <= 2 and dur > 600.0 and not manifest.get("blackboard") and _is_silent(manifest)


def _transcode_audio(
    src_mp3: Path,
    dst_mp3: Path,
    *,
    audio_bitrate: str,
    eff_speed: float,
    active_end_s: float | None,
) -> None:
    dst_mp3.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
    # The stationary tail is measured on the input recording clock. Applying
    # -t to the output would cut a 2x recording short after atempo=0.5.
    if active_end_s is not None and active_end_s > 5.0:
        cmd.extend(["-t", f"{active_end_s:.2f}"])
    cmd.extend(["-i", str(src_mp3)])
    if eff_speed > 1.05 or eff_speed < 0.95:
        cmd.extend(["-af", _build_atempo_chain(eff_speed)])
    cmd.extend(["-ac", "1", "-ar", "16000", "-b:a", audio_bitrate, str(dst_mp3)])
    subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)


def _split_mp3_if_oversize(
    mp3_path: Path,
    max_bytes: int,
) -> list[Path]:
    """Stream-copy split an MP3 exceeding `max_bytes` into `<stem>_part01.mp3`, ..."""
    if not mp3_path.is_file() or max_bytes <= 0 or mp3_path.stat().st_size <= max_bytes:
        return [mp3_path] if mp3_path.is_file() else []

    # Split the actual output. Its duration may differ from both input and lecture.
    dur_s = float(probe_audio_fast(mp3_path).get("duration_s") or 0.0)
    if dur_s <= 0.0:
        raise ValueError(f"Cannot determine duration of {mp3_path.name}")

    sz = mp3_path.stat().st_size
    n_parts = max(2, math.ceil(sz / max(1.0, max_bytes * 0.92)))
    seg_s = max(1, math.ceil(dur_s / n_parts))
    stem = mp3_path.stem
    pattern = str(mp3_path.parent / f"{stem}_part%02d.mp3")

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(mp3_path),
        "-f",
        "segment",
        "-segment_time",
        str(seg_s),
        "-segment_start_number",
        "1",
        "-c",
        "copy",
        pattern,
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    parts = sorted(mp3_path.parent.glob(f"{stem}_part*.mp3"), key=lambda p: int(p.stem.split("_part")[-1]))
    if not parts or any(not 0 < p.stat().st_size <= max_bytes for p in parts):
        raise ValueError(f"Audio split failed to meet the file limit for {mp3_path.name}")
    return parts


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _previous_exports(out_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    try:
        data = json.loads((out_dir / "pack_manifest.json").read_text(encoding="utf-8"))
        return {(batch["batch"], item["session"]): item for batch in data["batches"] for item in batch["sessions"]}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _export_audio(
    src: Path,
    dst: Path,
    manifest: dict[str, Any],
    bitrate: str,
    max_bytes: int,
    previous: dict[str, Any],
) -> tuple[list[Path], str, str]:
    """Cache only verified outputs from the same recording and export settings."""
    audio = manifest.get("audio") or {}
    speed = float(manifest.get("effective_speed") or 1.0)
    seconds = float(audio.get("audio_sec") or 0.0)
    bps = _parse_bitrate_bps(audio.get("bitrate"))
    if bps is None and seconds > 0:
        bps = src.stat().st_size * 8.0 / seconds
    copy = 0.95 <= speed <= 1.05 and bps is not None and bps <= (_parse_bitrate_bps(bitrate) or 24000)
    end = None
    if speed > 1.05:
        tail = float(build_timeline(manifest)["coverage"]["tail_stationary_sec"])
        if tail >= 5.0 and seconds > tail + 10.0:
            end = seconds - tail + 2.0

    recipe = [_sha256(src), speed, end, copy, bitrate, max_bytes]
    key = hashlib.sha256(json.dumps(recipe).encode()).hexdigest()
    if previous.get("audio_key") == key:
        names = previous.get("audio") or []
        names = [names] if isinstance(names, str) else names
        hashes = previous.get("outputs") or {}
        if names and all(
            re.fullmatch(re.escape(dst.stem) + r"(?:_part\d+)?\.mp3", name)
            and (dst.parent / name).is_file()
            and _sha256(dst.parent / name) == hashes.get(name)
            for name in names
        ):
            return [dst.parent / name for name in names], key, "cached"

    # Work in an isolated directory. An old export may be a hard link to a recording.
    with TemporaryDirectory(dir=dst.parent) as tmp:
        staged = Path(tmp) / dst.name
        if copy:
            shutil.copyfile(src, staged)
        else:
            _transcode_audio(src, staged, audio_bitrate=bitrate, eff_speed=speed, active_end_s=end)
        parts = _split_mp3_if_oversize(staged, max_bytes)
        paths = [part.replace(dst.parent / part.name) for part in parts]
    return paths, key, "copied" if copy else "transcoded"


def _record_outputs(folder: Path, session: str, paths: list[Path], previous: dict[str, Any]) -> dict[str, str]:
    """Retire only obsolete pack outputs whose contents still match the last export."""
    current = {p.name: _sha256(p) for p in paths}
    pattern = re.compile(
        re.escape(session)
        + r"_(?:audio_24k(?:_part\d+)?\.mp3|sheets(?:_part\d+)?\.pdf|(?:ppt|bb)_sheet_\d+\.(?:jpg|png))"
    )
    old = previous.get("outputs")
    if isinstance(old, dict):
        for name, digest in old.items():
            if name not in current and pattern.fullmatch(name):
                path = folder / name
                if path.is_file() and not path.is_symlink() and _sha256(path) == digest:
                    path.unlink()
    return current


def _build_slide_items(slides: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for s in slides:
        resolved, _ = resolve_session_relpath(run_dir, str(s.get("path") or ""))
        if resolved is None:
            continue
        tag = s.get("_sheet_tag") or ("红笔" if s.get("has_annotations") else "PPT")
        lbl = f"#{int(s['index']):02d} | {format_mmss(float(s['t_start']))}-{format_mmss(float(s['t_end']))} | {tag}"
        items.append({"path": str(resolved), "label": lbl, "index": int(s["index"])})
    return items


def _build_bb_items(boards: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for b in boards:
        raw_rel = str(b.get("enhanced_path") or b.get("path") or b.get("raw_path") or "")
        resolved, _ = resolve_session_relpath(run_dir, raw_rel)
        if resolved is None:
            continue
        ts = float(b.get("lecture_ts") if b.get("lecture_ts") is not None else (b.get("t_start") or 0.0))
        lbl = f"BB#{int(b['index']):02d} | {format_mmss(ts)} | 黑板增强"
        items.append({"path": str(resolved), "label": lbl})
    return items


def pack_course_for_multimodal(
    course_dir: Path | None,
    out_dir: Path,
    *,
    session_dir: Path | None = None,
    session_nums: list[int] | None = None,
    batch_size: int = 4,
    audio_bitrate: str = "24k",
    sheet_format: str = "png",
    clean_sheets: bool = False,
    skip_empty: bool = False,
    compact_sheets: bool = False,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    force: bool = False,
    prompt_src: Path | None = None,
) -> dict[str, Any]:
    """Build clean batched/flat upload folders (24k MP3 + PDF/JPG/PNG/overview sheets + INDEX.md)."""
    o_dir = Path(out_dir).resolve()
    fmt = str(sheet_format or "png").strip().lower()
    if fmt not in ("pdf", "jpg", "png", "overview"):
        raise ValueError(f"Unsupported sheet_format: {sheet_format!r}")

    if session_dir is not None:
        s_only = Path(session_dir).resolve()
        if not s_only.is_dir():
            raise FileNotFoundError(f"Session directory not found: {s_only}")
        c_dir = s_only.parent
        names = [s_only.name]
        session_paths = {s_only.name: s_only}
    else:
        if course_dir is None:
            raise ValueError("Must supply either course_dir or session_dir")
        c_dir = Path(course_dir).resolve()
        if not c_dir.is_dir():
            raise FileNotFoundError(f"Course directory not found: {c_dir}")
        all_names = _discover_session_names(c_dir)
        if session_nums is not None:
            wanted = {int(x) for x in session_nums}
            names = [n for n in all_names if _session_num_from_name(n) in wanted]
        else:
            names = list(all_names)
        session_paths = {n: c_dir / n for n in names}

    if o_dir == c_dir or any(o_dir.is_relative_to(s_dir.resolve()) for s_dir in session_paths.values()):
        raise ValueError("Choose an export directory outside the source sessions")
    if not names:
        raise ValueError(f"No matching sessions found under {c_dir}")

    o_dir.mkdir(parents=True, exist_ok=True)
    bs_raw = int(batch_size)
    flat_mode = bs_raw <= 0
    bs = len(names) if flat_mode else max(1, bs_raw)

    previous_exports = _previous_exports(o_dir)
    batches_summary: list[dict[str, Any]] = []
    index_rows: list[str] = []
    warnings: list[str] = []
    total_bytes = 0
    total_files = 0
    copied_audio = 0
    transcoded_audio = 0
    copied_sheets = 0

    for b_idx in range(0, len(names), bs):
        chunk = names[b_idx : b_idx + bs]
        batch_no = b_idx // bs + 1
        if flat_mode:
            batch_name = "flat"
            batch_dir = o_dir
        else:
            batch_name = (
                f"batch_{batch_no:02d}_{chunk[0]}-{chunk[-1]}" if len(chunk) > 1 else f"batch_{batch_no:02d}_{chunk[0]}"
            )
            batch_dir = o_dir / batch_name
        batch_dir.mkdir(parents=True, exist_ok=True)

        info_lines = [
            f"课程：{c_dir.name}",
            f"批次：{batch_name}（{', '.join(chunk)}）",
            "说明：拼图每格左上角印有 #NN / BB#NN 编号；请仅用该编号生成 [Sxx|Pnn|MM:SS] 或 [Sxx|Bnn|MM:SS] 引用。",
        ]
        batch_bytes = 0
        batch_files = 0
        batch_items: list[dict[str, Any]] = []

        for s_name in chunk:
            s_dir = session_paths[s_name]
            try:
                manifest, m_path, capture_id = load_session_manifest(s_dir)
            except (OSError, ValueError) as exc:
                msg = f"{s_name}: 无法读取 manifest（{type(exc).__name__}）"
                warnings.append(msg)
                info_lines.append(f"- {msg}")
                batch_items.append({"session": s_name, "status": "missing_manifest"})
                index_rows.append(f"| `{s_name}` | — | — | — | — | 缺少 manifest |")
                continue

            run_dir = m_path.parent
            previous = previous_exports.get((batch_name, s_name), {})
            audio_src = resolve_audio_path(run_dir, manifest)
            flags = _session_health_flags(manifest, audio_src)
            is_empty = _is_empty_session(manifest)
            ppt_raw_n = len(manifest.get("slides") or [])
            bb_raw_n = len(manifest.get("blackboard") or [])
            existing_slides_n = sum(
                1 for s in (manifest.get("slides") or [])
                if resolve_session_relpath(run_dir, str(s.get("path") or ""))[0] is not None
            )
            existing_bb_n = sum(
                1 for b in (manifest.get("blackboard") or [])
                if resolve_session_relpath(run_dir, str(b.get("enhanced_path") or b.get("path") or b.get("raw_path") or ""))[0] is not None
            )
            missing_slides_n = max(0, ppt_raw_n - existing_slides_n)
            missing_bb_n = max(0, bb_raw_n - existing_bb_n)
            if missing_slides_n > 0:
                flags.append(f"缺失 {missing_slides_n}/{ppt_raw_n} 张课件原图")
            if missing_bb_n > 0:
                flags.append(f"缺失 {missing_bb_n}/{bb_raw_n} 张板书原图")

            if skip_empty and is_empty:
                _record_outputs(batch_dir, s_name, [], previous)
                note = "空录跳过（--skip-empty）"
                warnings.append(f"{s_name}: {note}")
                info_lines.append(f"- {s_name}｜已跳过｜{note}")
                batch_items.append(
                    {
                        "session": s_name,
                        "capture_id": capture_id,
                        "status": "skipped_empty",
                        "slides": ppt_raw_n,
                        "blackboard": bb_raw_n,
                        "flags": flags,
                    }
                )
                index_rows.append(f"| `{s_name}` | 跳过 | {ppt_raw_n}→0 | {bb_raw_n} | 0 | {note} |")
                continue

            if fmt == "overview":
                from vision.contact_sheet import build_overview

                preview = build_overview(manifest, run_dir, batch_dir, s_name)
                if preview:
                    p_path = Path(preview)
                    sz = p_path.stat().st_size
                    batch_bytes += sz
                    batch_files += 1
                    copied_sheets += 1
                    status_note = "；".join(flags) if flags else "正常"
                    index_rows.append(
                        f"| `{s_name}` | 略过 | {ppt_raw_n} | {bb_raw_n} | `{p_path.name}` ({sz / 1048576.0:.2f} MB) | {status_note} |"
                    )
                    batch_items.append(
                        {
                            "session": s_name,
                            "capture_id": capture_id,
                            "overview": p_path.name,
                            "slides": ppt_raw_n,
                            "blackboard": bb_raw_n,
                            "flags": flags,
                        }
                    )
                else:
                    msg = f"{s_name}: 无可用课件或板书生成概览图"
                    warnings.append(msg)
                    index_rows.append(f"| `{s_name}` | 略过 | {ppt_raw_n} | {bb_raw_n} | 0 | 无可用画面 |")
                continue

            audio_paths: list[Path] = []
            audio_key = None
            if (
                audio_src is not None
                and not _is_silent(manifest)
                and manifest.get("stop_reason") != "empty_room_skipped"
            ):
                audio_paths, audio_key, action = _export_audio(
                    audio_src,
                    batch_dir / f"{s_name}_audio_24k.mp3",
                    manifest,
                    audio_bitrate,
                    max_file_bytes,
                    {} if force else previous,
                )
                copied_audio += int(action == "copied")
                transcoded_audio += int(action == "transcoded")
            audio_out_names = [ap.name for ap in audio_paths]
            audio_bytes = sum(ap.stat().st_size for ap in audio_paths)
            batch_bytes += audio_bytes
            batch_files += len(audio_paths)
            audio_mb_total = audio_bytes / 1048576.0

            sheet_paths: list[Path] = []
            sheet_count = 0
            sheet_files_desc = "0"
            kept_slides_n = ppt_raw_n
            kept_bb_n = bb_raw_n
            filter_stats: dict[str, int] | None = None
            bb_filter_stats: dict[str, int] | None = None
            sheets_dir = run_dir / "sheets"
            has_prebuilt_sheets = sheets_dir.is_dir() and any(sheets_dir.glob("*_sheet_*.png"))
            rebuild_needed = (
                fmt in ("pdf", "jpg")
                or clean_sheets
                or compact_sheets
                or (("sheets" in manifest) and not has_prebuilt_sheets)
            )

            if rebuild_needed:
                from vision.contact_sheet import (
                    build_contact_sheet_images,
                    build_contact_sheets,
                    filter_blackboard_for_sheets,
                    filter_slides_for_sheets,
                    save_sheets_pdf,
                )

                slides_list = list(manifest.get("slides") or [])
                bb_list = list(manifest.get("blackboard") or [])
                if clean_sheets and not compact_sheets:
                    if slides_list:
                        slides_list, filter_stats = filter_slides_for_sheets(slides_list, run_dir)
                    if bb_list:
                        bb_list, bb_filter_stats = filter_blackboard_for_sheets(bb_list, run_dir)
                elif compact_sheets and slides_list:
                    rep = select_representative_slides(manifest)
                    keep_idx = set(rep.get("kept_indices") or []) | referenced_slide_indices(run_dir)
                    slides_list = [s for s in slides_list if s.get("has_annotations") or int(s["index"]) in keep_idx]
                ppt_items = _build_slide_items(slides_list, run_dir)
                kept_slides_n = len(ppt_items)
                kept_indices = [item["index"] for item in ppt_items]
                bb_items = _build_bb_items(bb_list, run_dir)
                kept_bb_n = len(bb_items)

                if fmt == "pdf":
                    ppt_imgs = build_contact_sheet_images(
                        ppt_items, cols=3, rows=2, min_tile_w=400, max_tile_w=540, trim_pillarbox=True
                    )
                    bb_imgs = build_contact_sheet_images(
                        bb_items, cols=2, rows=2, min_tile_w=460, max_tile_w=640, trim_pillarbox=False
                    )
                    all_imgs = ppt_imgs + bb_imgs
                    pdf_paths = save_sheets_pdf(all_imgs, batch_dir, f"{s_name}_sheets", max_bytes=max_file_bytes)
                    sheet_paths.extend(pdf_paths)
                    for pf in pdf_paths:
                        batch_bytes += pf.stat().st_size
                        batch_files += 1
                    sheet_count = len(all_imgs)
                    copied_sheets += len(pdf_paths)
                    pdf_mb = sum(p.stat().st_size for p in pdf_paths) / (1024.0 * 1024.0)
                    sheet_files_desc = f"{', '.join(p.name for p in pdf_paths)} ({sheet_count}p, {pdf_mb:.2f} MB)"
                else:
                    jq = 86 if fmt == "jpg" else None
                    ppt_paths = build_contact_sheets(
                        ppt_items,
                        batch_dir,
                        prefix=f"{s_name}_ppt_sheet",
                        cols=3,
                        rows=2,
                        min_tile_w=400,
                        max_tile_w=540,
                        jpeg_quality=jq,
                        trim_pillarbox=True,
                    )
                    bb_paths = build_contact_sheets(
                        bb_items,
                        batch_dir,
                        prefix=f"{s_name}_bb_sheet",
                        cols=2,
                        rows=2,
                        min_tile_w=460,
                        max_tile_w=640,
                        jpeg_quality=jq,
                        trim_pillarbox=False,
                    )
                    for sp_str in ppt_paths + bb_paths:
                        sp_p = Path(sp_str)
                        sheet_paths.append(sp_p)
                        batch_bytes += sp_p.stat().st_size
                        batch_files += 1
                        copied_sheets += 1
                        sheet_count += 1
                    sheet_files_desc = f"{sheet_count} {fmt}"
            else:
                sheets_dir = run_dir / "sheets"
                if sheets_dir.is_dir():
                    for pattern, prefix in (("ppt_sheet_*.png", "ppt"), ("bb_sheet_*.png", "bb")):
                        for sp in sorted(sheets_dir.glob(pattern)):
                            m_num = re.search(r"_(\d+)\.png$", sp.name)
                            suffix = m_num.group(1) if m_num else sp.stem
                            dst_s = batch_dir / f"{s_name}_{prefix}_sheet_{suffix}.png"
                            shutil.copyfile(sp, dst_s)
                            sheet_paths.append(dst_s)
                            copied_sheets += 1
                            sheet_count += 1
                            batch_bytes += dst_s.stat().st_size
                            batch_files += 1
                    sheet_files_desc = f"{sheet_count} png"

            status_note = "；".join(flags) if flags else "正常"
            bb_cell = f"{bb_raw_n}→{kept_bb_n}" if (clean_sheets and rebuild_needed and not compact_sheets) else f"{bb_raw_n}"
            info_lines.append(
                f"- {s_name}｜PPT {ppt_raw_n}→{kept_slides_n} 页｜板书 {bb_cell} 张｜音频 {len(audio_out_names)} 份｜{status_note}"
            )
            if flags:
                warnings.append(f"{s_name}: {status_note}")
            audio_cell = (
                f"{audio_mb_total:.2f} MB" + (f" ({len(audio_out_names)}段)" if len(audio_out_names) > 1 else "")
                if audio_out_names
                else "略过"
            )
            index_rows.append(
                f"| `{s_name}` | {audio_cell} | {ppt_raw_n}→{kept_slides_n} | {bb_cell} | {sheet_files_desc} | {status_note} |"
            )
            item_entry: dict[str, Any] = {
                "session": s_name,
                "capture_id": capture_id,
                "kept_indices": kept_indices if rebuild_needed else None,
                "outputs": _record_outputs(batch_dir, s_name, audio_paths + sheet_paths, previous),
                "audio_key": audio_key,
                "audio": audio_out_names[0]
                if len(audio_out_names) == 1
                else (audio_out_names if audio_out_names else ""),
                "sheets": sheet_count,
                "slides": ppt_raw_n,
                "kept_slides": kept_slides_n,
                "missing_slides": missing_slides_n,
                "blackboard": bb_raw_n,
                "kept_blackboard": kept_bb_n,
                "missing_blackboard": missing_bb_n,
                "flags": flags,
            }
            if filter_stats is not None:
                item_entry["filter_stats"] = filter_stats
            if bb_filter_stats is not None:
                item_entry["bb_filter_stats"] = bb_filter_stats
            batch_items.append(item_entry)

        if not flat_mode and fmt != "overview":
            info_path = batch_dir / "batch_info.txt"
            info_path.write_text("\n".join(info_lines[:32]) + "\n", encoding="utf-8", newline="\n")
            batch_bytes += info_path.stat().st_size
            batch_files += 1

        total_bytes += batch_bytes
        total_files += batch_files
        batches_summary.append(
            {
                "batch": batch_name,
                "path": str(batch_dir),
                "sessions": batch_items,
                "file_count": batch_files,
                "bytes": batch_bytes,
            }
        )

    prompt_file = prompt_src if prompt_src is not None else DEFAULT_PROMPT_PATH
    prompt_out = ""
    if fmt != "overview" and prompt_file.is_file():
        dst_prompt = o_dir / "GEMINI_PROMPTS.md"
        shutil.copy2(prompt_file, dst_prompt)
        prompt_out = str(dst_prompt)
        total_bytes += dst_prompt.stat().st_size
        total_files += 1

    index_lines = [
        f"# {c_dir.name} · 打包上传核对清单",
        "",
        f"> 格式：`{fmt}` ｜ 精简过滤：`{bool(clean_sheets)}` ｜ 跳过空录：`{bool(skip_empty)}` ｜ 单文件上限：`{max_file_bytes / 1_000_000:.1f} MB`",
        "",
        "| 节次 | 音频 | 课件 (原→精简) | 板书 | 输出拼图/页数 | 状态/备注 |",
        "| --- | --- | --- | --- | --- | --- |",
        *index_rows,
        "",
    ]
    index_path = o_dir / "INDEX.md"
    index_path.write_text("\n".join(index_lines), encoding="utf-8", newline="\n")
    total_bytes += index_path.stat().st_size
    total_files += 1

    summary = {
        "schema_version": "1.2.0",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "course": c_dir.name,
        "out_dir": str(o_dir),
        "batch_size": bs_raw,
        "sheet_format": fmt,
        "clean_sheets": bool(clean_sheets),
        "skip_empty": bool(skip_empty),
        "audio_bitrate": audio_bitrate,
        "compact_sheets": bool(compact_sheets),
        "batches": batches_summary,
        "totals": {
            "sessions": len(names),
            "batches": len(batches_summary),
            "files": total_files,
            "bytes": total_bytes,
            "mib": round(total_bytes / (1024 * 1024), 2),
            "audio_copied": copied_audio,
            "audio_transcoded": transcoded_audio,
            "sheets_copied": copied_sheets,
        },
        "index_file": str(index_path),
        "prompt_file": prompt_out,
        "warnings": warnings,
    }
    (o_dir / "pack_manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )
    return summary
