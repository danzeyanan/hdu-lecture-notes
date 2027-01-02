"""Pure-stdlib offline course auditor & representative slide selector.

Read-only on course directories; writes audit.json and 待复核.md to a separate report_dir.
Runs identically on Windows and WSL/Linux without Chrome, PyAudio, or Win32 APIs.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.timeline import build_timeline, format_mmss, load_session_manifest

AUDIT_RULE_VERSION = "1.2.0"
_KNOWN_SUBDIRS = ("slides", "blackboard", "sheets", "runs")
_KNOWN_ROOT_FILES = ("audio.mp3", "notes.md", "manifest.json")
_EXPLICIT_NO_VOD_RE = re.compile(r"暂无回放|暂无视频|暂未上传|未生成回放")


def resolve_session_relpath(session_dir: Path, raw_path: str) -> tuple[Path | None, str]:
    """Resolve a relative or legacy absolute path strictly within `session_dir`.

    Returns `(resolved_path_or_None, status)` where status is one of:
      "ok_rel", "ok_legacy_migrated", "path_traversal", "missing", "external_or_unmapped".
    """
    s_dir = Path(session_dir).resolve()
    cleaned = unquote(str(raw_path or "").split("#", 1)[0]).strip()
    if not cleaned:
        return None, "missing"
    if re.match(r"^[a-zA-Z]+://", cleaned) and not cleaned.lower().startswith("file://"):
        return None, "external_or_unmapped"

    norm = cleaned.replace("\\", "/")
    # Check legacy Windows/POSIX absolute paths
    is_abs = bool(re.match(r"^[a-zA-Z]:/", norm)) or norm.startswith("/")
    if is_abs:
        migrated_rel: str | None = None
        for sub in _KNOWN_SUBDIRS:
            token = f"/{sub}/"
            idx = norm.lower().rfind(token)
            if idx != -1:
                migrated_rel = norm[idx + 1 :]
                break
        if migrated_rel is None:
            base = norm.rsplit("/", 1)[-1]
            if base.lower() in _KNOWN_ROOT_FILES:
                migrated_rel = base
        if migrated_rel is None:
            return None, "external_or_unmapped"
        target = (s_dir / migrated_rel).resolve()
        if not target.is_relative_to(s_dir):
            return None, "path_traversal"
        return (target, "ok_legacy_migrated") if target.is_file() else (None, "missing")

    rel = norm[2:] if norm.startswith("./") else norm
    target = (s_dir / rel).resolve()
    if not target.is_relative_to(s_dir):
        return None, "path_traversal"
    return (target, "ok_rel") if target.is_file() else (None, "missing")


def relpath_str(path: Path | str, base_dir: Path) -> str:
    """Return POSIX relative path when inside `base_dir`, else POSIX path."""
    try:
        return Path(path).resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def resolve_audio_path(run_dir: Path, manifest: dict[str, Any]) -> Path | None:
    """Use the active run even if a legacy manifest points to a previous absolute location."""
    raw = str((manifest.get("audio") or {}).get("out_mp3_path") or "audio.mp3")
    audio, _ = resolve_session_relpath(run_dir, raw)
    if audio is None and raw != "audio.mp3":
        audio, _ = resolve_session_relpath(run_dir, "audio.mp3")
    return audio


def select_representative_slides(
    manifest: dict[str, Any],
    cited_slide_indices: set[int] | None = None,
    burst_gap_sec: float = 12.0,
    max_non_cited: int = 45,
) -> dict[str, Any]:
    """Select representative slides offline without deleting or mutating original PNGs.

    Keep cited and annotated slides present in the manifest. Check missing references separately.
    Collapses dense single-frame camera/motion bursts into one stable representative per window.
    """
    slides = list(manifest.get("slides") or [])
    cited = set(int(i) for i in (cited_slide_indices or set()))
    total = len(slides)
    if total == 0:
        return {
            "total": 0,
            "kept": 0,
            "kept_indices": [],
            "dropped_indices": [],
            "single_frame_total": 0,
            "cited_total": 0,
            "cited_retained": 0,
            "reduction_ratio": 0.0,
        }

    mandatory: set[int] = set()
    candidates: list[dict[str, Any]] = []
    for sl in slides:
        idx = int(sl["index"])
        if idx in cited or bool(sl.get("has_annotations")):
            mandatory.add(idx)
        else:
            candidates.append(sl)

    # Group contiguous single-frame runs separated by < burst_gap_sec
    selected_extra: set[int] = set()
    burst: list[dict[str, Any]] = []

    def _flush_burst() -> None:
        if not burst:
            return
        # Prefer slide with largest frame_count; break ties by middle of burst
        best = max(burst, key=lambda x: (int(x.get("frame_count") or 0), -abs(burst.index(x) - len(burst) // 2)))
        selected_extra.add(int(best["index"]))
        burst.clear()

    for sl in candidates:
        fc = int(sl.get("frame_count") or 0)
        if fc == 1:
            if not burst:
                burst.append(sl)
            else:
                prev_t = float(burst[-1].get("t_end") or burst[-1].get("t_start") or 0.0)
                cur_t = float(sl.get("t_start") or 0.0)
                if 0.0 <= (cur_t - prev_t) <= burst_gap_sec:
                    burst.append(sl)
                else:
                    _flush_burst()
                    burst.append(sl)
        else:
            _flush_burst()
            selected_extra.add(int(sl["index"]))
    _flush_burst()

    # If still over budget for non-cited slides, prioritize multi-frame slides and preserve endpoints
    if len(selected_extra) > max_non_cited and max_non_cited > 0:
        fc_by_idx = {int(sl["index"]): int(sl.get("frame_count") or 0) for sl in slides}

        def _thin_inclusive(items: list[int], target: int) -> list[int]:
            if target <= 0 or not items:
                return []
            if len(items) <= target:
                return list(items)
            if target == 1:
                return [items[0]]
            idxs = [int(round(i * (len(items) - 1) / float(target - 1))) for i in range(target)]
            return [items[j] for j in dict.fromkeys(idxs)]

        multi_frame = sorted(i for i in selected_extra if fc_by_idx.get(i, 0) >= 2)
        single_frame = sorted(i for i in selected_extra if fc_by_idx.get(i, 0) <= 1)
        if len(multi_frame) >= max_non_cited:
            selected_extra = set(_thin_inclusive(multi_frame, max_non_cited))
        else:
            selected_extra = set(multi_frame) | set(
                _thin_inclusive(single_frame, max_non_cited - len(multi_frame))
            )

    kept = sorted(mandatory | selected_extra)
    kept_set = set(kept)
    dropped = [int(sl["index"]) for sl in slides if int(sl["index"]) not in kept_set]
    cited_retained = sum(1 for i in cited if i in kept_set)
    return {
        "total": total,
        "kept": len(kept),
        "kept_indices": kept,
        "dropped_indices": dropped,
        "single_frame_total": sum(1 for sl in slides if int(sl.get("frame_count") or 0) == 1),
        "cited_total": len(cited),
        "cited_retained": cited_retained,
        "reduction_ratio": round(1.0 - (len(kept) / float(total)), 4),
    }


def probe_audio_fast(mp3_path: Path) -> dict[str, Any]:
    """Quick stream probe using ffprobe when available."""
    if not mp3_path.is_file():
        return {"verified": False, "status": "missing", "duration_s": None}
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {"verified": False, "status": "ffprobe_missing", "duration_s": None}
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name,sample_rate,channels,duration:format=duration,size",
                "-of",
                "json",
                str(mp3_path),
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"verified": False, "status": f"ffprobe_error:{type(exc).__name__}", "duration_s": None}
    if proc.returncode != 0:
        return {"verified": False, "status": "probe_failed", "stderr": proc.stderr.strip()[:300], "duration_s": None}
    try:
        info = json.loads(proc.stdout or "{}")
        streams = info.get("streams") or []
        fmt = info.get("format") or {}
        if not streams:
            return {"verified": False, "status": "no_audio_stream", "duration_s": None}
        st = streams[0]
        dur_raw = st.get("duration") or fmt.get("duration")
        dur = float(dur_raw) if dur_raw is not None else None
        return {
            "verified": True,
            "status": "ok",
            "codec": st.get("codec_name"),
            "sample_rate": int(st["sample_rate"]) if st.get("sample_rate") else None,
            "channels": int(st["channels"]) if st.get("channels") else None,
            "duration_s": round(dur, 3) if dur is not None else None,
        }
    except Exception as exc:
        return {"verified": False, "status": f"parse_error:{type(exc).__name__}", "duration_s": None}


def probe_audio_deep(mp3_path: Path, noise_db: str = "-55dB", min_dur_s: float = 5.0) -> dict[str, Any]:
    """Full decode + FFmpeg silencedetect screen (no audio playback)."""
    if not mp3_path.is_file():
        return {"verified": False, "decode": "missing", "quiet_spans": [], "tail_quiet_s": None}
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {"verified": False, "decode": "ffmpeg_missing", "quiet_spans": [], "tail_quiet_s": None}
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-nostats",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-f",
                "mp3",
                "-i",
                str(mp3_path),
                "-map",
                "0:a:0",
                "-af",
                f"silencedetect=noise={noise_db}:d={min_dur_s:g}",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=150,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {"verified": False, "decode": "failed_or_timeout", "quiet_spans": [], "tail_quiet_s": None}
    if proc.returncode != 0:
        return {
            "verified": True,
            "decode": "error",
            "stderr": proc.stderr.strip()[:400],
            "quiet_spans": [],
            "tail_quiet_s": None,
        }
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", proc.stderr)]
    ends = [(float(b), float(d)) for b, d in re.findall(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", proc.stderr)]
    spans: list[dict[str, float]] = []
    for idx, (end_t, dur_t) in enumerate(ends):
        start_t = starts[idx] if idx < len(starts) else max(0.0, end_t - dur_t)
        spans.append({"start_s": round(start_t, 3), "end_s": round(end_t, 3), "duration_s": round(dur_t, 3)})
    return {
        "verified": True,
        "decode": "ok",
        "quiet_count": len(spans),
        "longest_quiet_s": round(max((s["duration_s"] for s in spans), default=0.0), 3),
        "quiet_spans": spans,
        "last_quiet": spans[-1] if spans else None,
    }


def _file_sig(path: Path) -> str:
    if not path.is_file():
        return "missing"
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime_ns)}"


def _session_fingerprint(
    session_dir: Path,
    manifest_path: Path | None,
    deep_audio: bool,
    resolved_audio_path: Path | None = None,
) -> str:
    h = hashlib.sha256()
    h.update(f"rules={AUDIT_RULE_VERSION}|deep={int(deep_audio)}|".encode("utf-8"))
    s_dir = Path(session_dir).resolve()
    candidates: list[tuple[str, Path | None]] = [
        ("current.json", s_dir / "current.json"),
        (
            f"manifest:{manifest_path.relative_to(s_dir).as_posix()}" if (manifest_path and manifest_path.resolve().is_relative_to(s_dir)) else "manifest",
            manifest_path,
        ),
        (
            f"audio:{resolved_audio_path.relative_to(s_dir).as_posix()}" if (resolved_audio_path and resolved_audio_path.resolve().is_relative_to(s_dir)) else "audio",
            resolved_audio_path if resolved_audio_path is not None else (s_dir / "audio.mp3"),
        ),
        ("notes.md", s_dir / "notes.md"),
        ("select_error.json", s_dir / "select_error.json"),
    ]
    for label, p in candidates:
        if p is not None:
            h.update(f"{label}={_file_sig(p)}|".encode("utf-8"))
    return h.hexdigest()[:16]


def _inspect_notes_refs(session_dir: Path, slides: list[dict[str, Any]]) -> dict[str, Any]:
    notes_path = session_dir / "notes.md"
    if not notes_path.is_file():
        return {
            "notes_exists": False,
            "md_chars": 0,
            "png_refs": 0,
            "broken_png_refs": 0,
            "mp3_links": 0,
            "traversal_refs": 0,
            "legacy_abs_refs": 0,
            "cited_slide_indices": [],
            "exam_word_count": 0,
        }
    md = notes_path.read_text(encoding="utf-8-sig")
    refs = re.findall(r"\]\(([^)]+)\)", md)
    png_refs = 0
    broken_png = 0
    traversal = 0
    legacy_abs = 0
    mp3_links = 0
    cited_indices: set[int] = set()
    for raw in refs:
        target = unquote(raw.split("#", 1)[0]).strip()
        low = target.lower()
        if low.endswith(".mp3"):
            mp3_links += 1
        if low.endswith(".png"):
            png_refs += 1
            resolved, status = resolve_session_relpath(session_dir, target)
            if status == "path_traversal":
                traversal += 1
                broken_png += 1
            elif status == "ok_legacy_migrated":
                legacy_abs += 1
            elif resolved is None:
                broken_png += 1
            m = re.fullmatch(r"(?:\./)?slides/slide_(\d+)\.png", target.replace("\\", "/"))
            if m:
                cited_indices.add(int(m.group(1)))
    return {
        "notes_exists": True,
        "md_chars": len(md),
        "png_refs": png_refs,
        "broken_png_refs": broken_png,
        "mp3_links": mp3_links,
        "traversal_refs": traversal,
        "legacy_abs_refs": legacy_abs,
        "cited_slide_indices": sorted(cited_indices),
        "mermaid": "```mermaid" in md,
        "self_test": "自测" in md,
        "exam_word_count": md.count("必考"),
    }


def _discover_session_names(course_dir: Path) -> list[str]:
    names: set[str] = set()
    for d in course_dir.iterdir():
        if d.is_dir() and re.fullmatch(r"S\d{2,}", d.name):
            names.add(d.name)
    for meta_name in ("queue_manifest.json", "course_audit.json"):
        mp = course_dir / meta_name
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8-sig"))
                for item in data.get("results") or data.get("sessions") or []:
                    nm = item.get("session") or item.get("id")
                    if isinstance(nm, str) and re.fullmatch(r"S\d{2,}", nm):
                        names.add(nm)
                for n in data.get("requested_sessions") or []:
                    names.add(f"S{int(n):02d}")
            except Exception:
                pass
    return sorted(names)


def _format_remediation(row: dict[str, Any]) -> tuple[str, str]:
    st = row["status"]
    if st == "select_failed":
        return "未取得回放，原因待确认；可重新在已授权界面核查空状态", "确认界面确有可播视频后再排队；勿凭相邻节编写内容"
    if st == "no_vod_confirmed":
        return "平台界面明确提示暂无回放", "保留缺口标注，无需补录"
    if st == "missing_manifest":
        return "目录缺少 manifest.json（或仅残留空文件）", "重新录制或核实是否误删清单"
    if st == "missing_on_disk":
        return "历史队列记录存在但本地目录缺失", "确认目录是否被移动或需重新采集"
    if row["stop_reason"] == "empty_room_skipped":
        return "预检判定为空教室/无有效课容（已省流跳过）", "如需强行采集请加 --no-empty-room-skip"
    if row["stop_reason"] == "time_range_clip":
        return "局部时间段补采片段（不覆盖完整节次指针）", "按需对照补采时段查看高清原图或拼图"
    reasons = []
    remedies = []
    if row["stop_reason"] == "max_minutes_reached":
        tl = row.get("lecture_coverage") or {}
        tail_s = float(row.get("audio_integrity", {}).get("tail_quiet_s") or tl.get("tail_stationary_sec") or 0.0)
        if tail_s >= 60.0:
            reasons.append(f"达到上限结束，末尾低电平约 {tail_s:.1f}s（可缩短读窗，勿裁原声）")
        else:
            reasons.append("达到时长上限结束，需核对尾段是否缺课")
        remedies.append("核查尾段是否有答疑或补充考点；确认无缺漏可不补录")
    if row["audio_integrity"].get("silence_alert"):
        reasons.append("实时静音告警曾触发")
        remedies.append("对照静默区间确认是否仅为上下课空窗")
    if row["visual_mode"] == "fallback_v3":
        reasons.append("曾触发 fallback_v3（静帧/最小化告警）")
        remedies.append("抽查对应时段课件是否完整")
    if st == "partial":
        cov_r = float((row.get("lecture_coverage") or {}).get("audio_coverage_ratio") or (row.get("lecture_coverage") or {}).get("coverage_ratio") or 0.0)
        return f"音频未覆盖完整课程（覆盖率 {cov_r * 100:.1f}%）", "核对源视频与音轨长度或重新拉取；勿用残缺音轨跳过续跑"
    if not row["audio_integrity"].get("ok"):
        reasons.append(f"音频完整性异常：{row['audio_integrity'].get('issues')}")
        remedies.append("保留旧目录，核对音频文件与缺失区间后按需补采")
    if row["note_refs"].get("broken_png_refs", 0) > 0:
        reasons.append(f"笔记存在 {row['note_refs']['broken_png_refs']} 处断裂 PNG 引用")
        remedies.append("修复相对路径或核对原图")
    if row.get("slide_selection", {}).get("single_frame_total", 0) >= 80:
        sc = row["slide_selection"]
        reasons.append(f"单帧图片较多（{sc['total']} 张，单帧 {sc['single_frame_total']} 张）")
        remedies.append(f"离线筛选后保留 {sc['kept']} 张代表帧，另核对引用缺失和批注")
    if not reasons and st == "review":
        tl = row.get("lecture_coverage") or {}
        dur = float(tl.get("duration") or 0.0)
        cov_s = float(tl.get("covered_lecture_sec") or 0.0)
        cov_r = float(tl.get("audio_coverage_ratio") or tl.get("coverage_ratio") or 0.0)
        shortfall = dur - cov_s if dur > 0.0 else 0.0
        if 1.0 < shortfall <= 10.0:
            reasons.append(f"音画尾差 {shortfall:.1f}s（音频覆盖 {cov_r * 100:.1f}%，常见于源封装微小起止偏移）")
            remedies.append("通常无需补录，核对最后数秒无遗漏即可")
    return "；".join(reasons) or "待人工复核", "；".join(remedies) or "按受影响时段抽查"


def audit_course(
    course_dir: Path,
    report_dir: Path,
    deep_audio: bool = False,
) -> dict[str, Any]:
    """Perform strictly read-only audit of a course directory and write reports to report_dir."""
    c_dir = Path(course_dir).resolve()
    r_dir = Path(report_dir).resolve()
    if not c_dir.is_dir():
        raise FileNotFoundError(f"Course directory not found: {c_dir}")
    r_dir.mkdir(parents=True, exist_ok=True)

    cache_path = r_dir / "audit.json"
    cached_by_id: dict[str, dict[str, Any]] = {}
    if cache_path.is_file():
        try:
            old = json.loads(cache_path.read_text(encoding="utf-8-sig"))
            if old.get("rule_version") == AUDIT_RULE_VERSION and bool(old.get("deep_audio")) == bool(deep_audio):
                for item in old.get("sessions") or []:
                    if item.get("id") and item.get("fingerprint"):
                        cached_by_id[item["id"]] = item
        except Exception:
            cached_by_id = {}

    session_names = _discover_session_names(c_dir)
    rows: list[dict[str, Any]] = []
    cache_hits = 0

    for sid in session_names:
        s_dir = c_dir / sid
        if not s_dir.is_dir():
            rows.append(
                {
                    "id": sid,
                    "status": "missing_on_disk",
                    "legacy_resume_skip": False,
                    "stop_reason": None,
                    "visual_mode": None,
                    "audio_integrity": {"ok": False, "issues": ["dir_missing"]},
                    "lecture_coverage": {},
                    "note_refs": {},
                    "basis": "历史队列记录存在但本地目录缺失",
                    "remediation": "确认目录位置或重新录制",
                }
            )
            continue

        sel_err_path = s_dir / "select_error.json"
        has_manifest = (s_dir / "current.json").is_file() or (s_dir / "manifest.json").is_file()
        if not has_manifest:
            if sel_err_path.is_file():
                err_txt = ""
                try:
                    ed = json.loads(sel_err_path.read_text(encoding="utf-8-sig"))
                    err_txt = str(ed.get("error") or "")
                except Exception:
                    err_txt = "unreadable select_error.json"
                explicit_empty = bool(_EXPLICIT_NO_VOD_RE.search(err_txt))
                st = "no_vod_confirmed" if explicit_empty else "select_failed"
                row = {
                    "id": sid,
                    "status": st,
                    "legacy_resume_skip": False,
                    "stop_reason": "select_failed",
                    "visual_mode": None,
                    "error": err_txt,
                    "audio_integrity": {"ok": False, "issues": ["no_manifest"]},
                    "lecture_coverage": {},
                    "note_refs": {},
                }
            else:
                row = {
                    "id": sid,
                    "status": "missing_manifest",
                    "legacy_resume_skip": False,
                    "stop_reason": None,
                    "visual_mode": None,
                    "audio_integrity": {"ok": False, "issues": ["missing_manifest"]},
                    "lecture_coverage": {},
                    "note_refs": {},
                }
            basis, rem = _format_remediation(row)
            row["basis"] = basis
            row["remediation"] = rem
            rows.append(row)
            continue

        try:
            manifest, m_path, capture_id = load_session_manifest(s_dir)
        except Exception as exc:
            row = {
                "id": sid,
                "status": "missing_manifest",
                "legacy_resume_skip": False,
                "stop_reason": "manifest_error",
                "visual_mode": None,
                "error": str(exc),
                "audio_integrity": {"ok": False, "issues": [f"manifest_error:{type(exc).__name__}"]},
                "lecture_coverage": {},
                "note_refs": {},
            }
            basis, rem = _format_remediation(row)
            row["basis"] = basis
            row["remediation"] = rem
            rows.append(row)
            continue

        a_info = manifest.get("audio") or {}
        raw_audio_path = str(a_info.get("out_mp3_path") or "audio.mp3")
        resolved_mp3, mp3_status = resolve_session_relpath(m_path.parent, raw_audio_path)
        if resolved_mp3 is None and (m_path.parent / "audio.mp3").is_file():
            resolved_mp3 = m_path.parent / "audio.mp3"
            mp3_status = "ok_rel"

        fp = _session_fingerprint(s_dir, m_path, deep_audio, resolved_audio_path=resolved_mp3)
        if sid in cached_by_id and cached_by_id[sid].get("fingerprint") == fp:
            rows.append(cached_by_id[sid])
            cache_hits += 1
            continue

        mp3_exists = resolved_mp3 is not None and resolved_mp3.is_file()
        mp3_bytes = resolved_mp3.stat().st_size if mp3_exists else 0
        expected_bytes = int(a_info.get("file_bytes") or 0)
        size_matches = mp3_exists and (expected_bytes == 0 or mp3_bytes == expected_bytes)

        stop_reason = manifest.get("stop_reason")
        is_empty_skipped = stop_reason == "empty_room_skipped"
        is_time_clip = stop_reason == "time_range_clip"
        audio_skipped = bool(a_info.get("skipped"))

        fast_probe = probe_audio_fast(resolved_mp3) if mp3_exists else {"verified": False, "status": "missing", "duration_s": None}
        deep_probe = probe_audio_deep(resolved_mp3) if (deep_audio and mp3_exists) else None

        audio_sec = float(a_info.get("audio_sec") or 0.0)
        tail_quiet_s = None
        if deep_probe and deep_probe.get("decode") == "ok":
            lq = deep_probe.get("last_quiet")
            if lq and abs(float(lq["end_s"]) - audio_sec) <= 1.0:
                tail_quiet_s = float(lq["duration_s"])
            else:
                tail_quiet_s = 0.0

        issues: list[str] = []
        if is_empty_skipped:
            issues.append("empty_room_skipped")
        elif is_time_clip and audio_skipped:
            issues.append("audio_skipped_time_range")
        else:
            if not mp3_exists:
                issues.append("mp3_missing")
            elif mp3_bytes < 10_000:
                issues.append(f"mp3_too_small:{mp3_bytes}B")
            if expected_bytes > 0 and not size_matches:
                issues.append(f"size_mismatch:{mp3_bytes}!={expected_bytes}")
            if a_info.get("writer_error"):
                issues.append(f"writer_error:{a_info['writer_error']}")
            if a_info.get("ffmpeg_returncode") not in (None, 0):
                issues.append(f"ffmpeg_rc:{a_info['ffmpeg_returncode']}")
            if a_info.get("drain_timeout"):
                issues.append("drain_timeout")
            if float(a_info.get("dropped_sec") or 0.0) > 2.0:
                issues.append(f"dropped_sec:{a_info['dropped_sec']}")
            if fast_probe.get("verified") is True and fast_probe.get("status") != "ok":
                issues.append(f"ffprobe:{fast_probe['status']}")
            if deep_probe and deep_probe.get("decode") == "error":
                issues.append("ffmpeg_decode_error")
            if (
                fast_probe.get("duration_s") is not None
                and audio_sec > 5.0
                and abs(float(fast_probe["duration_s"]) - audio_sec) > 5.0
            ):
                issues.append(f"truncated_or_drift:{fast_probe['duration_s']}vs{audio_sec}")

        timeline = build_timeline(manifest, audio_duration_override=fast_probe.get("duration_s") or audio_sec)
        cov = timeline["coverage"]

        note_refs = _inspect_notes_refs(s_dir, manifest.get("slides") or [])
        slide_files = {p.name for p in (m_path.parent / "slides").glob("slide_*.png")} if (m_path.parent / "slides").is_dir() else set()
        manifest_slide_names: set[str] = set()
        legacy_slide_abs = 0
        slide_traversal = 0
        for sl in manifest.get("slides") or []:
            sp, st_s = resolve_session_relpath(m_path.parent, str(sl.get("path") or ""))
            if st_s == "ok_legacy_migrated":
                legacy_slide_abs += 1
            elif st_s == "path_traversal":
                slide_traversal += 1
            if sp is not None:
                manifest_slide_names.add(sp.name)
            else:
                manifest_slide_names.add(Path(str(sl.get("path") or "").replace("\\", "/")).name)

        slide_sel = select_representative_slides(manifest, set(note_refs.get("cited_slide_indices") or []))
        visual_mode = manifest.get("visual_mode")
        silence_alert = bool(a_info.get("silence_alert"))
        legacy_skip = (
            stop_reason == "video_ended"
            and a_info.get("silence_alert") is False
            and expected_bytes > 10_000
        )

        # Separate audio integrity from coverage & review status (unified with capture_state)
        audio_ok = len(issues) == 0
        tl_dur = float(timeline.get("duration") or 0.0)
        tl_cov_ratio = float(cov.get("audio_coverage_ratio") if cov.get("audio_coverage_ratio") is not None else cov.get("coverage_ratio") or 0.0)
        covered_s = float(cov.get("covered_lecture_sec") or 0.0)
        mt = manifest.get("media_timing") or {}
        eff_speed = float(manifest.get("effective_speed") or manifest.get("speed_hint") or 1.0)
        # Legacy 2-point fixture (start + ended=True) has 0-width segments even when audio_sec*speed covers duration
        legacy_two_pt_full = (
            not mt
            and int(timeline.get("point_count") or 0) <= 2
            and tl_dur > 0.0
            and audio_sec > 0.0
            and (audio_sec * max(0.5, eff_speed)) >= (tl_dur - 1.0)
            and (fast_probe.get("duration_s") is None or (float(fast_probe["duration_s"]) * max(0.5, eff_speed)) >= (tl_dur - 1.0))
        )
        shortfall_s = 0.0 if legacy_two_pt_full else (max(0.0, tl_dur - covered_s) if tl_dur > 0.0 else 0.0)
        exp_samples = int(mt.get("audio_samples_expected") or a_info.get("expected_samples") or 0)
        got_samples = int(mt.get("audio_samples_received") or a_info.get("received_samples") or 0)
        samples_incomplete = bool(exp_samples > 0 and got_samples < exp_samples)
        if tl_dur > 0.0 and fast_probe.get("duration_s") is not None and not legacy_two_pt_full:
            effective_audio_dur = float(fast_probe["duration_s"]) * (1.0 if mt else max(0.5, eff_speed))
            if (tl_dur - effective_audio_dur) > 1.0:
                shortfall_s = max(shortfall_s, tl_dur - effective_audio_dur)
                tl_cov_ratio = min(tl_cov_ratio, round(max(0.0, effective_audio_dur / tl_dur), 4))

        if is_empty_skipped:
            status = "review"
        elif is_time_clip:
            status = "partial" if (audio_skipped or audio_ok) else "failed"
        elif not audio_ok:
            status = "failed"
        elif stop_reason == "max_lecture_minutes_reached":
            status = "partial"
        elif stop_reason == "video_ended":
            if tl_dur > 0.0 and shortfall_s > 1.0:
                status = "partial" if tl_cov_ratio < 0.90 else "review"
            elif samples_incomplete or silence_alert or visual_mode == "fallback_v3" or note_refs["broken_png_refs"] > 0:
                status = "review"
            else:
                status = "complete"
        elif stop_reason == "max_minutes_reached":
            status = "review" if tl_cov_ratio >= 0.90 else "partial"
        else:
            status = "review"

        row = {
            "id": sid,
            "capture_id": capture_id,
            "fingerprint": fp,
            "status": status,
            "legacy_resume_skip": legacy_skip,
            "stop_reason": stop_reason,
            "visual_mode": visual_mode,
            "audio_integrity": {
                "ok": audio_ok,
                "issues": issues,
                "path_status": mp3_status,
                "file_bytes": mp3_bytes,
                "size_matches_manifest": size_matches,
                "audio_sec": round(audio_sec, 3),
                "max_rms": a_info.get("max_rms"),
                "silence_alert": silence_alert,
                "ffprobe": fast_probe,
                "deep_decode": deep_probe,
                "tail_quiet_s": tail_quiet_s,
            },
            "lecture_coverage": {
                "duration": timeline["duration"],
                "covered_lecture_sec": cov["covered_lecture_sec"],
                "coverage_ratio": cov["coverage_ratio"],
                "audio_coverage_ratio": cov.get("audio_coverage_ratio", cov["coverage_ratio"]),
                "visual_range": cov.get("visual_range"),
                "playable_audio_range": cov.get("playable_audio_range"),
                "video_only_ranges": cov.get("video_only_ranges", []),
                "gaps": cov["gaps"],
                "tail_stationary_sec": cov["tail_stationary_sec"],
                "rollbacks": timeline["rollbacks"],
                "sync_points": timeline["point_count"],
            },
            "slide_stats": {
                "total": len(manifest.get("slides") or []),
                "single_frame": slide_sel["single_frame_total"],
                "orphan_files": len(slide_files - manifest_slide_names),
                "missing_files": len(manifest_slide_names - slide_files),
                "legacy_abs_paths": legacy_slide_abs,
                "path_traversals": slide_traversal,
            },
            "slide_selection": slide_sel,
            "note_refs": note_refs,
        }
        basis, rem = _format_remediation(row)
        row["basis"] = basis
        row["remediation"] = rem
        rows.append(row)

    status_counts = dict(Counter(r["status"] for r in rows))
    totals = {
        "sessions_total": len(rows),
        "legacy_resume_skip": sum(1 for r in rows if r.get("legacy_resume_skip")),
        "slides_total": sum(r.get("slide_stats", {}).get("total", 0) for r in rows),
        "single_frame_total": sum(r.get("slide_stats", {}).get("single_frame", 0) for r in rows),
        "png_refs_total": sum(r.get("note_refs", {}).get("png_refs", 0) for r in rows),
        "broken_png_refs": sum(r.get("note_refs", {}).get("broken_png_refs", 0) for r in rows),
        "mp3_links": sum(r.get("note_refs", {}).get("mp3_links", 0) for r in rows),
        "md_chars": sum(r.get("note_refs", {}).get("md_chars", 0) for r in rows),
        "cache_hits": cache_hits,
    }
    report = {
        "rule_version": AUDIT_RULE_VERSION,
        "course_dir_name": c_dir.name,
        "deep_audio": bool(deep_audio),
        "status_counts": status_counts,
        "totals": totals,
        "sessions": rows,
    }
    cache_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write 待复核.md with ONLY items needing attention
    needs = [
        r for r in rows
        if r["status"] != "complete"
        or r.get("slide_selection", {}).get("single_frame_total", 0) >= 80
        or r.get("lecture_coverage", {}).get("rollbacks")
    ]
    lines = [
        f"# {c_dir.name} · 离线体检待复核清单",
        "",
        f"> 规则版本：`{AUDIT_RULE_VERSION}` ｜ 深度解码：`{deep_audio}` ｜ 总节次：`{len(rows)}` ｜ 旧 `--resume` 跳过：`{totals['legacy_resume_skip']}`",
        f"> 状态分布：{json.dumps(status_counts, ensure_ascii=False)} ｜ 图片引用：`{totals['png_refs_total']}`（断裂 `{totals['broken_png_refs']}`）｜ MP3 回听链：`{totals['mp3_links']}`",
        "",
        "| 节次 | 状态 | 异常依据与时段 | 最低成本补救建议 |",
        "| --- | --- | --- | --- |",
    ]
    for r in needs:
        extra = ""
        rbs = (r.get("lecture_coverage") or {}).get("rollbacks") or []
        if rbs:
            rb0 = rbs[0]
            extra = f"；回退 MP3 {format_mmss(rb0['audio_from'])}→{format_mmss(rb0['audio_to'])}（课堂 {format_mmss(rb0['lecture_from'])}→{format_mmss(rb0['lecture_to'])}）"
        lines.append(f"| `{r['id']}` | `{r['status']}` | {r['basis']}{extra} | {r['remediation']} |")
    if not needs:
        lines.append("| — | `ok` | 无异常节次 | — |")
    (r_dir / "待复核.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report
