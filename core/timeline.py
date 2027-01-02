"""Pure-stdlib timeline segmentation, dual-time interpolation, and offline review HTML.

Works with zero Windows/PyAudio/Chrome/PIL dependencies on both Windows and WSL/Linux.
Supports both versioned (`current.json` -> `runs/<run_id>/manifest.json`) and legacy
flat (`manifest.json`) session directories.
"""

from __future__ import annotations

import html
import json
import math
import statistics
from pathlib import Path
from typing import Any


def format_mmss(sec: float | None) -> str:
    """Format seconds as MM:SS (or HH:MM:SS if >= 1 hour)."""
    if sec is None or not math.isfinite(float(sec)):
        return "未知"
    s = max(0, int(round(float(sec))))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def format_mmss_precise(sec: float | None) -> str:
    """Format seconds as MM:SS.dd for exact anchor display."""
    if sec is None or not math.isfinite(float(sec)):
        return "未知"
    s = max(0.0, float(sec))
    h = int(s // 3600)
    rem = s - h * 3600
    m = int(rem // 60)
    ss = rem - m * 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{ss:05.2f}"
    return f"{m:02d}:{ss:05.2f}"


def load_session_manifest(session_dir: Path) -> tuple[dict[str, Any], Path, str]:
    """Load manifest from versioned `current.json` or legacy flat `manifest.json`.

    Returns `(manifest_dict, manifest_path, capture_id)`.
    Refuses paths escaping `session_dir`.
    """
    s_dir = Path(session_dir).resolve()
    current_ptr = s_dir / "current.json"
    if current_ptr.is_file():
        ptr = json.loads(current_ptr.read_text(encoding="utf-8-sig"))
        rel = str(ptr.get("manifest_path") or "").replace("\\", "/").lstrip("/")
        if not rel:
            raise ValueError(f"current.json missing manifest_path in {s_dir}")
        m_path = (s_dir / rel).resolve()
        if not m_path.is_relative_to(s_dir):
            raise ValueError(f"current.json manifest_path escapes session_dir: {rel!r}")
        if not m_path.is_file():
            raise FileNotFoundError(f"Versioned manifest not found: {m_path}")
        capture_id = str(ptr.get("run_id") or m_path.parent.name or "versioned")
        data = json.loads(m_path.read_text(encoding="utf-8-sig"))
        return data, m_path, capture_id

    legacy_path = s_dir / "manifest.json"
    if not legacy_path.is_file():
        raise FileNotFoundError(f"manifest.json not found in {s_dir}")
    data = json.loads(legacy_path.read_text(encoding="utf-8-sig"))
    capture_id = str(data.get("run_id") or "legacy")
    return data, legacy_path, capture_id


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[list[float]]:
    cleaned = sorted(
        (float(a), float(b))
        for a, b in intervals
        if math.isfinite(a) and math.isfinite(b) and b > a
    )
    if not cleaned:
        return []
    merged: list[list[float]] = [[cleaned[0][0], cleaned[0][1]]]
    for a, b in cleaned[1:]:
        if a <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _compute_gaps(merged: list[list[float]], start: float, end: float) -> list[list[float]]:
    gaps: list[list[float]] = []
    cur = float(start)
    for a, b in merged:
        if a > cur + 1.0:
            gaps.append([round(cur, 2), round(a, 2)])
        cur = max(cur, b)
    if end > cur + 1.0:
        gaps.append([round(cur, 2), round(float(end), 2)])
    return gaps


def build_timeline(
    manifest: dict[str, Any],
    audio_duration_override: float | None = None,
    target_range: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Build segmented timeline preserving recorded order (never sorted by lecture time)."""
    raw_pts = manifest.get("sync_points") or []
    events = manifest.get("events") or []
    audio_info = manifest.get("audio") or {}
    audio_sec_total = (
        float(audio_duration_override)
        if audio_duration_override is not None
        else float(audio_info.get("audio_sec") or 0.0)
    )

    pts: list[dict[str, Any]] = []
    for idx, p in enumerate(raw_pts):
        try:
            a = float(p["audio_sec"])
            v = float(p["video_currentTime"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(a) and math.isfinite(v)):
            continue
        pts.append(
            {
                "idx": idx,
                "a": a,
                "v": v,
                "wall": float(p.get("wall_sec") or 0.0),
                "dur": float(p.get("duration") or 0.0),
                "rate": float(p.get("playbackRate") or manifest.get("effective_speed") or 1.0),
                "paused": bool(p.get("paused", False)),
                "ended": bool(p.get("ended", False)),
            }
        )

    duration = max((p["dur"] for p in pts if math.isfinite(p["dur"]) and p["dur"] > 0), default=0.0)
    media_timing = manifest.get("media_timing") or {}
    for mt_key in ("target_duration_s", "source_video_duration_s"):
        try:
            mt_val = float(media_timing.get(mt_key) or 0.0)
        except (TypeError, ValueError):
            mt_val = 0.0
        if math.isfinite(mt_val) and mt_val > duration:
            duration = mt_val

    # Identify explicit jump/seek/nudge/rollback event wall times
    event_audio_breaks: list[float] = []
    event_wall_breaks: list[float] = []
    for ev in events:
        if ev.get("kind") in ("seek", "nudge", "rollback", "jump", "rebind"):
            if ev.get("audio_sec") is not None:
                event_audio_breaks.append(float(ev["audio_sec"]))
            if ev.get("wall_sec") is not None:
                event_wall_breaks.append(float(ev["wall_sec"]))

    # Estimate typical sampling interval
    das = [pts[i]["a"] - pts[i - 1]["a"] for i in range(1, len(pts)) if pts[i]["a"] > pts[i - 1]["a"] + 1e-6]
    median_da = float(statistics.median(das)) if das else 2.0
    max_normal_da = max(8.0, 4.0 * median_da)

    segments: list[dict[str, Any]] = []
    rollbacks: list[dict[str, Any]] = []
    jumps: list[dict[str, Any]] = []
    cur_pts: list[dict[str, Any]] = []

    def _point_state(p: dict[str, Any]) -> str:
        return "paused" if (p["paused"] or p["ended"]) else "playing"

    def _flush_cur(kind_override: str | None = None) -> None:
        if not cur_pts:
            return
        seg_id = f"seg_{len(segments) + 1:02d}"
        kind = kind_override or _point_state(cur_pts[0])
        a_start = cur_pts[0]["a"]
        a_end = cur_pts[-1]["a"]
        v_start = cur_pts[0]["v"]
        v_end = cur_pts[-1]["v"]
        rates = [p["rate"] for p in cur_pts if p["rate"] > 0]
        eff_rate = round(float(statistics.median(rates)), 3) if rates else 1.0
        # Ensure playing segment keeps monotonic video_currentTime
        segments.append(
            {
                "id": seg_id,
                "kind": kind,
                "audio_start": round(a_start, 3),
                "audio_end": round(a_end, 3),
                "lecture_start": round(v_start, 3),
                "lecture_end": round(v_end, 3),
                "effective_rate": eff_rate,
                "point_count": len(cur_pts),
                "points": [[round(p["a"], 3), round(p["v"], 3)] for p in cur_pts],
                "estimated": len(events) == 0,
            }
        )

    for i, p in enumerate(pts):
        if not cur_pts:
            cur_pts = [p]
            continue

        prev = cur_pts[-1]
        da = p["a"] - prev["a"]
        dv = p["v"] - prev["v"]
        rate = prev["rate"] if prev["rate"] > 0 else float(manifest.get("effective_speed") or 1.0)
        prev_state = _point_state(prev)
        cur_state = _point_state(p)

        explicit_break = any(prev["a"] < eb <= p["a"] for eb in event_audio_breaks) or any(
            prev["wall"] < wb <= p["wall"] for wb in event_wall_breaks
        )

        split = False
        reason = ""
        if explicit_break:
            split = True
            reason = "event"
        elif da <= 1e-6:
            split = True
            reason = "non_monotonic_audio"
        elif da > max_normal_da:
            split = True
            reason = "sampling_gap"
        elif dv < -0.25:
            split = True
            reason = "rollback"
            rollbacks.append(
                {
                    "audio_from": round(prev["a"], 3),
                    "audio_to": round(p["a"], 3),
                    "lecture_from": round(prev["v"], 3),
                    "lecture_to": round(p["v"], 3),
                }
            )
        elif cur_state != prev_state:
            split = True
            reason = "state_change"
        elif cur_state == "playing":
            jump_thresh = max(0.25, rate * da * 1.5 + 3.0)
            if dv > jump_thresh:
                split = True
                reason = "forward_jump"
                jumps.append(
                    {
                        "audio_from": round(prev["a"], 3),
                        "audio_to": round(p["a"], 3),
                        "lecture_from": round(prev["v"], 3),
                        "lecture_to": round(p["v"], 3),
                    }
                )
            elif da >= 0.5 and rate > 0:
                slope = dv / da
                if not (0.5 * rate <= slope <= 1.5 * rate):
                    # Stationary/buffering or abnormal speed step
                    if abs(dv) <= 0.1 and da >= 1.5:
                        split = True
                        reason = "stationary"
                    elif abs(slope - rate) > max(0.5, 0.5 * rate):
                        split = True
                        reason = "slope_change"

        if split:
            _flush_cur()
            if reason in ("rollback", "forward_jump", "sampling_gap"):
                segments.append(
                    {
                        "id": f"gap_{len(segments) + 1:02d}",
                        "kind": "jump" if reason in ("rollback", "forward_jump") else "gap",
                        "reason": reason,
                        "audio_start": round(prev["a"], 3),
                        "audio_end": round(p["a"], 3),
                        "lecture_start": round(prev["v"], 3),
                        "lecture_end": round(p["v"], 3),
                        "effective_rate": 0.0,
                        "point_count": 0,
                        "points": [],
                        "estimated": len(events) == 0,
                    }
                )
            cur_pts = [p]
        else:
            cur_pts.append(p)

    _flush_cur()

    # Reclassify trailing stationary region (video stops changing while audio keeps growing)
    tail_stationary_sec = 0.0
    if pts:
        j = len(pts) - 1
        while j > 0 and abs(pts[j - 1]["v"] - pts[-1]["v"]) <= 0.1:
            j -= 1
        tail_stationary_sec = round(max(0.0, pts[-1]["a"] - pts[j]["a"]), 3)
        if tail_stationary_sec >= 5.0:
            tail_v = pts[-1]["v"]
            for seg in reversed(segments):
                if seg["kind"] in ("jump", "gap"):
                    continue
                if abs(seg["lecture_start"] - tail_v) <= 0.15 and abs(seg["lecture_end"] - tail_v) <= 0.15:
                    seg["kind"] = "stationary_tail"
                else:
                    break

    # Mark any segments overlapping recorded audio anomalies (dropped frames or silence spans)
    silence_spans = audio_info.get("silence_spans") or []
    anomalies: list[dict[str, Any]] = []
    for sp in silence_spans:
        anomalies.append(
            {
                "kind": "silence",
                "audio_start": round(float(sp.get("audio_start_s", 0.0)), 3),
                "audio_end": round(float(sp.get("audio_end_s", 0.0)), 3),
                "duration_s": round(float(sp.get("duration_s", 0.0)), 3),
            }
        )

    # Coverage uses union of valid playing intervals (rewatching counts ONCE)
    playing_intervals = [
        (float(seg["lecture_start"]), float(seg["lecture_end"]))
        for seg in segments
        if seg["kind"] == "playing" and float(seg["lecture_end"]) > float(seg["lecture_start"])
    ]
    merged_lecture = _merge_intervals(playing_intervals)
    covered_sec = round(sum(b - a for a, b in merged_lecture), 2)

    if target_range is not None:
        t0, t1 = float(target_range[0]), float(target_range[1])
    elif isinstance(media_timing.get("target_range"), list) and len(media_timing["target_range"]) == 2:
        t0, t1 = float(media_timing["target_range"][0]), float(media_timing["target_range"][1])
    elif duration > 0:
        t0, t1 = 0.0, duration
    elif merged_lecture:
        t0, t1 = merged_lecture[0][0], merged_lecture[-1][1]
    else:
        t0, t1 = 0.0, 0.0

    target_len = max(0.0, t1 - t0)
    coverage_ratio = round(min(1.0, covered_sec / target_len), 4) if target_len > 0 else 0.0
    gaps = _compute_gaps(merged_lecture, t0, t1) if target_len > 0 else []

    playable_audio_range = (
        [round(pts[0]["a"], 2), round(min(audio_sec_total or pts[-1]["a"], pts[-1]["a"]), 2)]
        if pts
        else ([0.0, round(audio_sec_total, 2)] if audio_sec_total > 0 else [0.0, 0.0])
    )
    video_only_ranges = [g for g in gaps if (g[1] - g[0]) > 1.0]

    return {
        "schema_version": "1.1.0",
        "capture_id": str(manifest.get("run_id") or "legacy"),
        "session": str(manifest.get("session") or ""),
        "course": str(manifest.get("course") or ""),
        "audio_sec": round(audio_sec_total, 3),
        "duration": round(duration, 3),
        "effective_speed": float(manifest.get("effective_speed") or manifest.get("speed_hint") or 1.0),
        "point_count": len(pts),
        "has_explicit_events": bool(events),
        "estimation_note": "measured" if events else "estimated_from_legacy_sync_points",
        "segments": segments,
        "coverage": {
            "target_range": [round(t0, 2), round(t1, 2)],
            "visual_range": [round(t0, 2), round(t1, 2)],
            "playable_audio_range": playable_audio_range,
            "covered_lecture_sec": covered_sec,
            "audio_covered_sec": covered_sec,
            "coverage_ratio": coverage_ratio,
            "audio_coverage_ratio": coverage_ratio,
            "merged_intervals": [[round(a, 2), round(b, 2)] for a, b in merged_lecture],
            "gaps": gaps,
            "video_only_ranges": video_only_ranges,
            "tail_stationary_sec": tail_stationary_sec,
        },
        "rollbacks": rollbacks,
        "jumps": jumps,
        "audio_anomalies": anomalies,
    }


def audio_to_lecture(timeline: dict[str, Any], audio_s: float) -> dict[str, Any]:
    """Map an MP3 audio timestamp to lecture timestamp without extrapolation or div-by-zero."""
    a = float(audio_s)
    segments = timeline.get("segments") or []
    valid_segs = [s for s in segments if s.get("kind") in ("playing", "paused", "stationary_tail")]
    if not valid_segs:
        return {"status": "unknown", "lecture_s": None, "segment_id": None, "kind": None}

    first_a = float(valid_segs[0]["audio_start"])
    last_a = float(valid_segs[-1]["audio_end"])
    if a < first_a - 0.05 or a > last_a + 0.05:
        return {
            "status": "out_of_range",
            "lecture_s": None,
            "segment_id": None,
            "kind": None,
            "recorded_audio_range": [round(first_a, 2), round(last_a, 2)],
        }

    for seg in segments:
        s_a0 = float(seg["audio_start"])
        s_a1 = float(seg["audio_end"])
        if not (s_a0 - 0.05 <= a <= s_a1 + 0.05):
            continue
        kind = seg["kind"]
        if kind in ("jump", "gap"):
            return {
                "status": "gap",
                "lecture_s": None,
                "segment_id": seg["id"],
                "kind": kind,
                "lecture_range": [seg["lecture_start"], seg["lecture_end"]],
            }
        if kind in ("paused", "stationary_tail"):
            return {
                "status": "stationary",
                "lecture_s": round(float(seg["lecture_start"]), 2),
                "segment_id": seg["id"],
                "kind": kind,
            }
        pts = seg.get("points") or []
        if not pts:
            return {"status": "unknown", "lecture_s": None, "segment_id": seg["id"], "kind": kind}
        if len(pts) == 1 or a <= pts[0][0]:
            return {"status": "ok", "lecture_s": round(float(pts[0][1]), 2), "segment_id": seg["id"], "kind": kind}
        if a >= pts[-1][0]:
            return {"status": "ok", "lecture_s": round(float(pts[-1][1]), 2), "segment_id": seg["id"], "kind": kind}
        for (a0, v0), (a1, v1) in zip(pts, pts[1:]):
            if a0 <= a <= a1:
                if abs(a1 - a0) <= 1e-9:
                    return {
                        "status": "ambiguous",
                        "lecture_s": None,
                        "lecture_range": [round(min(v0, v1), 2), round(max(v0, v1), 2)],
                        "segment_id": seg["id"],
                        "kind": kind,
                    }
                v = v0 + (a - a0) * (v1 - v0) / (a1 - a0)
                return {
                    "status": "ok",
                    "lecture_s": round(float(v), 2),
                    "segment_id": seg["id"],
                    "kind": kind,
                    "confidence": "interpolated" if timeline.get("has_explicit_events") else "estimated",
                }

    return {"status": "gap", "lecture_s": None, "segment_id": None, "kind": "unindexed"}


def lecture_to_audio(timeline: dict[str, Any], lecture_s: float) -> list[dict[str, Any]]:
    """Map a lecture timestamp to ALL matching audio candidates (handles rollbacks/rewatches)."""
    target_v = float(lecture_s)
    max_audio_s = float(timeline.get("audio_sec") or 0.0)
    candidates: list[dict[str, Any]] = []
    for seg in timeline.get("segments") or []:
        kind = seg.get("kind")
        if kind == "playing":
            pts = seg.get("points") or []
            if len(pts) == 1:
                a0, v0 = pts[0]
                if abs(v0 - target_v) <= 0.25 and (max_audio_s <= 0 or a0 <= max_audio_s + 0.05):
                    candidates.append(
                        {
                            "audio_s": round(float(min(a0, max_audio_s) if max_audio_s > 0 else a0), 2),
                            "segment_id": seg["id"],
                            "kind": "playing",
                            "confidence": "interpolated" if timeline.get("has_explicit_events") else "estimated",
                        }
                    )
                continue
            for (a0, v0), (a1, v1) in zip(pts, pts[1:]):
                lo, hi = (v0, v1) if v0 <= v1 else (v1, v0)
                if lo - 1e-6 <= target_v <= hi + 1e-6 and (v1 - v0) > 1e-6:
                    a = a0 + (target_v - v0) * (a1 - a0) / (v1 - v0)
                    if max_audio_s > 0 and a > max_audio_s + 0.05:
                        continue
                    candidates.append(
                        {
                            "audio_s": round(float(min(a, max_audio_s) if max_audio_s > 0 else a), 2),
                            "segment_id": seg["id"],
                            "kind": "playing",
                            "confidence": "interpolated" if timeline.get("has_explicit_events") else "estimated",
                        }
                    )
                    break
        elif kind in ("paused", "stationary_tail"):
            if abs(float(seg["lecture_start"]) - target_v) <= 0.5:
                candidates.append(
                    {
                        "audio_s": round(float(seg["audio_start"]), 2),
                        "audio_range": [round(float(seg["audio_start"]), 2), round(float(seg["audio_end"]), 2)],
                        "segment_id": seg["id"],
                        "kind": kind,
                        "confidence": "stationary",
                    }
                )
    return candidates


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def generate_review_html(
    session_meta: dict[str, Any],
    timeline: dict[str, Any],
    out_path: Path,
    audio_rel_path: str = "audio.mp3",
    evidence_items: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
    blackboard: list[dict[str, Any]] | None = None,
    preroll_sec: float = 3.0,
    subtitle_note: str = "",
) -> Path:
    """Generate a minimalist self-contained offline HTML5 review player (no autoplay, no CDN)."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    title = html.escape(f"{session_meta.get('course', '')} {session_meta.get('session', '')} 离线回听索引".strip())
    capture_id = html.escape(str(timeline.get("capture_id") or "legacy"))
    audio_src = html.escape(audio_rel_path.replace("\\", "/"), quote=True)
    cov = timeline.get("coverage") or {}
    cov_pct = f"{float(cov.get('coverage_ratio', 0.0)) * 100:.1f}%"
    tail_s = float(cov.get("tail_stationary_sec", 0.0))
    rollbacks = timeline.get("rollbacks") or []
    note_line = (
        f"版本：{capture_id} ｜ 有效覆盖：{cov_pct}（{format_mmss(cov.get('covered_lecture_sec'))} / "
        f"{format_mmss(timeline.get('duration'))}）｜ 尾段静止：{tail_s:.1f}s ｜ 回退次数：{len(rollbacks)}"
    )
    if subtitle_note:
        note_line = f"{note_line} ｜ {subtitle_note}"

    ev_rows_html: list[str] = []
    for item in evidence_items or []:
        ev_id = html.escape(str(item.get("id") or ""))
        claim = html.escape(str(item.get("claim") or ""))
        verif = html.escape(str(item.get("verification") or "needs_listen"))
        qual = html.escape(str(item.get("qualifier") or ""))
        btns = []
        for anc in item.get("anchors") or []:
            ls = anc.get("lecture_s")
            a_list = anc.get("audio_s")
            if isinstance(ls, list) and len(ls) >= 1:
                lec_lbl = f"{format_mmss(ls[0])}" + (f"–{format_mmss(ls[1])}" if len(ls) > 1 and ls[1] != ls[0] else "")
            else:
                lec_lbl = format_mmss(ls)
            if isinstance(a_list, list) and len(a_list) >= 1:
                a_start = float(a_list[0])
            elif isinstance(a_list, (int, float)):
                a_start = float(a_list)
            else:
                continue
            seg_lbl = html.escape(str(anc.get("segment_id") or ""))
            btns.append(
                f'<button class="play-btn" type="button" data-audio="{a_start:.2f}">'
                f'回听 课堂 {lec_lbl} / MP3 {format_mmss_precise(a_start)}'
                f'{f" ({seg_lbl})" if seg_lbl else ""}</button>'
            )
        qual_html = f'<div class="meta">限定条件：{qual}</div>' if qual else ""
        ev_rows_html.append(
            f'<div class="card"><div class="card-head"><strong>{ev_id}</strong>'
            f'<span class="tag tag-{verif}">{verif}</span></div>'
            f'<p>{claim}</p>{qual_html}<div class="btns">{"".join(btns)}</div></div>'
        )

    slide_rows_html: list[str] = []
    for sl in slides or []:
        idx = int(sl.get("index", 0))
        t0 = float(sl.get("t_start", 0.0))
        t1 = float(sl.get("t_end", t0))
        cands = lecture_to_audio(timeline, t0)
        btns = []
        for ci, c in enumerate(cands, 1):
            label_extra = f" · 候选{ci}" if len(cands) > 1 else ""
            a_val = float(c["audio_s"])
            btns.append(
                f'<button class="play-btn" type="button" data-audio="{a_val:.2f}">'
                f'MP3 {format_mmss_precise(a_val)} ({html.escape(c["segment_id"])}{label_extra})</button>'
            )
        if not btns:
            btns.append('<span class="meta">未录到该课堂时刻</span>')
        img_rel = str(sl.get("rel_path") or "")
        link_html = (
            f'<a href="{html.escape(img_rel, quote=True)}" target="_blank">打开原图</a>'
            if img_rel
            else "—"
        )
        slide_rows_html.append(
            f'<tr><td>#{idx:02d}</td><td>{format_mmss(t0)}–{format_mmss(t1)}</td>'
            f'<td>{" ".join(btns)}</td><td>{link_html}</td></tr>'
        )

    bb_rows_html: list[str] = []
    for bb in blackboard or []:
        idx = int(bb.get("index", 0))
        t0 = float(bb.get("t_start", 0.0))
        t1 = float(bb.get("t_end", t0))
        cands = lecture_to_audio(timeline, t0)
        btns = []
        for ci, c in enumerate(cands, 1):
            label_extra = f" · 候选{ci}" if len(cands) > 1 else ""
            a_val = float(c["audio_s"])
            btns.append(
                f'<button class="play-btn" type="button" data-audio="{a_val:.2f}">'
                f'MP3 {format_mmss_precise(a_val)} ({html.escape(c["segment_id"])}{label_extra})</button>'
            )
        if not btns:
            btns.append('<span class="meta">未录到该课堂时刻</span>')
        img_rel = str(bb.get("rel_path") or "")
        link_html = (
            f'<a href="{html.escape(img_rel, quote=True)}" target="_blank">打开板书</a>'
            if img_rel
            else "—"
        )
        bb_rows_html.append(
            f'<tr><td>BB#{idx:02d}</td><td>{format_mmss(t0)}–{format_mmss(t1)}</td>'
            f'<td>{" ".join(btns)}</td><td>{link_html}</td></tr>'
        )

    seg_rows_html: list[str] = []
    for seg in timeline.get("segments") or []:
        a0 = float(seg["audio_start"])
        a1 = float(seg["audio_end"])
        btn = (
            f'<button class="play-btn" type="button" data-audio="{a0:.2f}">从段首回听</button>'
            if seg["kind"] in ("playing", "paused", "stationary_tail")
            else "—"
        )
        seg_rows_html.append(
            f'<tr><td><code>{html.escape(seg["id"])}</code></td>'
            f'<td>{html.escape(seg["kind"])}</td>'
            f'<td>{format_mmss_precise(a0)}–{format_mmss_precise(a1)}</td>'
            f'<td>{format_mmss(seg["lecture_start"])}–{format_mmss(seg["lecture_end"])}</td>'
            f'<td>{seg["effective_rate"]:.2g}x</td><td>{btn}</td></tr>'
        )

    # Compact timeline payload embedded safely for interactive lookup
    compact_tl = {
        "capture_id": timeline.get("capture_id"),
        "segments": [
            {
                "id": s["id"],
                "kind": s["kind"],
                "audio_start": s["audio_start"],
                "audio_end": s["audio_end"],
                "lecture_start": s["lecture_start"],
                "lecture_end": s["lecture_end"],
                "points": s["points"],
            }
            for s in (timeline.get("segments") or [])
        ],
    }

    ev_section = (
        f'<h2>证据与考点回听</h2>{"".join(ev_rows_html)}'
        if ev_rows_html
        else ""
    )
    sl_section = (
        '<h2>课件时间映射</h2><table><thead><tr><th>页码</th><th>课堂时间</th><th>回听入口（提前 3s）</th><th>原图</th></tr></thead>'
        f'<tbody>{"".join(slide_rows_html)}</tbody></table>'
        if slide_rows_html
        else ""
    )
    bb_section = (
        '<h2>板书时间映射</h2><table><thead><tr><th>板书</th><th>课堂时间</th><th>回听入口（提前 3s）</th><th>原图</th></tr></thead>'
        f'<tbody>{"".join(bb_rows_html)}</tbody></table>'
        if bb_rows_html
        else ""
    )

    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; max-width: 980px; margin: 0 auto; padding: 18px 20px 60px; color: #1e293b; background: #f8fafc; line-height: 1.5; }}
  h1 {{ font-size: 20px; margin: 0 0 6px; }}
  h2 {{ font-size: 16px; margin: 22px 0 10px; border-bottom: 1px solid #cbd5e1; padding-bottom: 4px; }}
  .sub {{ color: #475569; font-size: 13px; margin-bottom: 14px; }}
  .player-bar {{ position: sticky; top: 0; background: #fff; border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px 12px; box-shadow: 0 2px 6px rgba(15,23,42,.06); z-index: 10; }}
  audio {{ width: 100%; height: 36px; }}
  .lookup {{ display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap; align-items: center; font-size: 13px; }}
  input[type="text"] {{ padding: 4px 8px; border: 1px solid #94a3b8; border-radius: 4px; width: 110px; }}
  .play-btn {{ background: #eff6ff; border: 1px solid #93c5fd; color: #1d4ed8; padding: 3px 9px; border-radius: 5px; cursor: pointer; font-size: 12px; margin: 2px 4px 2px 0; }}
  .play-btn:hover {{ background: #dbeafe; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
  .tag {{ font-size: 11px; padding: 1px 7px; border-radius: 99px; background: #e2e8f0; color: #334155; }}
  .tag-verified {{ background: #dcfce7; color: #166534; }}
  .tag-needs_listen {{ background: #fef3c7; color: #92400e; }}
  .tag-downgraded {{ background: #fee2e2; color: #991b1b; }}
  .meta {{ color: #64748b; font-size: 12px; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; font-size: 13px; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 6px 8px; text-align: left; vertical-align: top; }}
  th {{ background: #f1f5f9; }}
  #lookup-out {{ color: #0f172a; }}
  .status-line {{ font-size: 12px; color: #475569; margin-top: 4px; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="sub">{html.escape(note_line)} ｜ 提示：点击按钮将自动提前 {preroll_sec:g} 秒定位播放，不自动播</div>
<div class="player-bar">
  <audio id="player" controls preload="metadata" src="{audio_src}"></audio>
  <div class="lookup">
    <label for="lec-in">按课堂时间查找 (MM:SS)：</label>
    <input id="lec-in" type="text" placeholder="如 14:56">
    <button class="play-btn" type="button" id="lec-btn">定位候选</button>
    <span id="lookup-out"></span>
  </div>
  <div class="status-line" id="cur-pos">若宿主禁用脚本，请直接使用上方播放器拖动至各行标注的 MP3 时间。</div>
</div>
{ev_section}
{sl_section}
{bb_section}
<h2>分段索引（按录制顺序）</h2>
<table><thead><tr><th>段号</th><th>类型</th><th>MP3 区间</th><th>课堂区间</th><th>倍速</th><th>操作</th></tr></thead>
<tbody>{"".join(seg_rows_html)}</tbody></table>
<script id="tl-data" type="application/json">{_safe_json_for_script(compact_tl)}</script>
<script>
(() => {{
  const PREROLL = {float(preroll_sec):.2f};
  const audio = document.getElementById('player');
  const posEl = document.getElementById('cur-pos');
  const tl = JSON.parse(document.getElementById('tl-data').textContent || '{{}}');

  audio.addEventListener('error', () => {{
    posEl.textContent = '本地录音未找到（可能已在考后归档）；文本与引用原图仍可离线查看。';
    posEl.style.color = '#b45309';
  }});

  function fmt(s) {{
    const x = Math.max(0, Number(s) || 0);
    const m = Math.floor(x / 60), ss = (x - m * 60).toFixed(2).padStart(5, '0');
    return String(m).padStart(2, '0') + ':' + ss;
  }}
  function seekAndPlay(targetAudio) {{
    const dest = Math.max(0, (Number(targetAudio) || 0) - PREROLL);
    const go = () => {{ audio.currentTime = dest; audio.play().catch(() => {{}}); }};
    if (audio.readyState >= 1) go();
    else {{ audio.addEventListener('loadedmetadata', go, {{ once: true }}); audio.load(); }}
    posEl.textContent = '已定位至 MP3 ' + fmt(dest) + '（目标 ' + fmt(targetAudio) + '，提前 ' + PREROLL + 's）';
  }}
  document.addEventListener('click', (e) => {{
    const btn = e.target.closest('button[data-audio]');
    if (btn) seekAndPlay(btn.getAttribute('data-audio'));
  }});
  function parseMMSS(txt) {{
    const parts = String(txt || '').trim().split(':').map(Number);
    if (parts.some(Number.isNaN)) return null;
    if (parts.length === 2) return parts[0] * 60 + parts[1];
    if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
    return parts.length === 1 ? parts[0] : null;
  }}
  function lookupLecture(lecS) {{
    const out = [];
    for (const seg of (tl.segments || [])) {{
      if (seg.kind === 'playing') {{
        const pts = seg.points || [];
        for (let i = 0; i + 1 < pts.length; i++) {{
          const [a0, v0] = pts[i], [a1, v1] = pts[i + 1];
          if (v1 > v0 && lecS >= v0 - 0.01 && lecS <= v1 + 0.01) {{
            const a = a0 + (lecS - v0) * (a1 - a0) / (v1 - v0);
            out.push({{ audio: a, seg: seg.id, kind: seg.kind }});
            break;
          }}
        }}
      }} else if ((seg.kind === 'paused' || seg.kind === 'stationary_tail') && Math.abs(seg.lecture_start - lecS) <= 0.5) {{
        out.push({{ audio: seg.audio_start, seg: seg.id, kind: seg.kind }});
      }}
    }}
    return out;
  }}
  document.getElementById('lec-btn').addEventListener('click', () => {{
    const val = parseMMSS(document.getElementById('lec-in').value);
    const box = document.getElementById('lookup-out');
    box.textContent = '';
    if (val === null) {{ box.textContent = '请输入 MM:SS 格式'; return; }}
    const hits = lookupLecture(val);
    if (!hits.length) {{ box.textContent = '未录到该课堂时刻'; return; }}
    hits.forEach((h, i) => {{
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'play-btn';
      b.setAttribute('data-audio', h.audio.toFixed(2));
      b.textContent = (hits.length > 1 ? ('候选' + (i + 1) + ' ') : '') + 'MP3 ' + fmt(h.audio) + ' (' + h.seg + ')';
      box.appendChild(b);
    }});
  }});
  function applyHash() {{
    const raw = (window.location.hash || '').replace(/^#/, '');
    if (!raw) return;
    const mT = raw.match(/(?:^|&)t=([0-9]+(?:\.[0-9]+)?)/);
    if (mT) {{
      const targetAudio = Number(mT[1]);
      if (!Number.isNaN(targetAudio)) {{
        const dest = Math.max(0, targetAudio - PREROLL);
        const setPos = () => {{ audio.currentTime = dest; }};
        if (audio.readyState >= 1) setPos();
        else {{ audio.addEventListener('loadedmetadata', setPos, {{ once: true }}); audio.load(); }}
        posEl.textContent = '链接定位至 MP3 ' + fmt(dest) + '（目标 ' + fmt(targetAudio) + '，点击播放按钮听原声）';
        const box = document.getElementById('lookup-out');
        box.textContent = '';
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'play-btn';
        b.setAttribute('data-audio', targetAudio.toFixed(2));
        b.textContent = '▶ 播放此处 (' + fmt(dest) + ')';
        box.appendChild(b);
      }}
      return;
    }}
    const mLec = raw.match(/(?:^|&)lec=([^&]+)/);
    if (mLec) {{
      const lecVal = decodeURIComponent(mLec[1]);
      document.getElementById('lec-in').value = lecVal;
      document.getElementById('lec-btn').click();
    }}
  }}
  window.addEventListener('DOMContentLoaded', applyHash);
  window.addEventListener('hashchange', applyHash);
}})();
</script>
</body>
</html>
"""
    out_path.write_text(page, encoding="utf-8")
    return out_path
