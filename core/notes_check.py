"""Pure-stdlib reading-plan generator and evidence/claim validator (`check-notes`).

Verifies:
1. Structure, unique evidence IDs, valid anchors, and local file link integrity.
2. Read-plan audio window coverage (unread windows cannot be silently skipped).
3. Claim-strength linting (strong assertions like 必考/不考/判零分/分值/考试日期 must be backed
   by verified evidence whose qualifier does not contradict a blanket statement).
4. Active-recall structure (worked examples hide answers inside `<details>` and do not embed
   `solution_check` slides before the fold).
5. Source fingerprint staleness & `manual_overrides.json` awareness.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.audit import probe_audio_deep, resolve_session_relpath, select_representative_slides
from core.timeline import audio_to_lecture, build_timeline, load_session_manifest

STRONG_CLAIM_TERMS = (
    "必考",
    "一定会考",
    "一定考",
    "确定考",
    "绝对不考",
    "不考",
    "判 0 分",
    "判零分",
    "记 0 分",
    "分值",
    "考试日期",
    "跳过第",
)
CONDITIONAL_QUALIFIERS = ("若", "如果", "假设", "通常", "一般", "预计", "暂定", "不作主体", "少考", "待确认", "待核")
REQUIRED_EVIDENCE_FIELDS = ("id", "session", "capture_id", "kind", "claim", "verification", "anchors")
VALID_VERIFICATIONS = frozenset({"verified", "needs_listen", "downgraded", "unverified", "conflict", "supplemental"})


def compute_source_fingerprint(session_dir: Path, manifest_path: Path, manifest: dict[str, Any]) -> str:
    """Compute stable lightweight fingerprint of source recording artifacts."""
    h = hashlib.sha256()
    h.update(f"slides={len(manifest.get('slides') or [])}|".encode("utf-8"))
    for p in (manifest_path, manifest_path.parent / "audio.mp3"):
        if p.is_file():
            st = p.stat()
            h.update(f"{p.name}:{st.st_size}:{int(st.st_mtime)}|".encode("utf-8"))
    return h.hexdigest()[:16]


def build_read_plan(
    session_dir: Path,
    out_dir: Path | None = None,
    *,
    window_min: float = 10.0,
    overlap_sec: float = 15.0,
    deep_audio: bool = False,
) -> dict[str, Any]:
    """Generate `read_plan.json` listing exact audio windows, sheets, and representative slides."""
    s_dir = Path(session_dir).resolve()
    manifest, m_path, capture_id = load_session_manifest(s_dir)
    tl = build_timeline(manifest)
    cov = tl["coverage"]
    audio_info = manifest.get("audio") or {}
    audio_sec = float(audio_info.get("audio_sec") or 0.0)
    tail_stat = float(cov.get("tail_stationary_sec") or 0.0)

    mp3_path = m_path.parent / "audio.mp3"
    tail_quiet_s = 0.0
    if deep_audio and mp3_path.is_file():
        dp = probe_audio_deep(mp3_path)
        lq = dp.get("last_quiet")
        if dp.get("decode") == "ok" and lq and abs(float(lq["end_s"]) - audio_sec) <= 1.0:
            tail_quiet_s = float(lq["duration_s"])

    # Exclude confirmed dead-air tail from main windows, while keeping an explicit spot-check window
    skip_tail_s = max(0.0, min(tail_quiet_s, tail_stat) if (tail_quiet_s > 60.0 and tail_stat > 60.0) else (tail_stat - 15.0 if tail_stat > 90.0 else 0.0))
    active_end_s = max(0.0, audio_sec - skip_tail_s) if skip_tail_s > 0 else audio_sec

    win_s = max(60.0, float(window_min) * 60.0)
    ov_s = max(0.0, min(win_s * 0.25, float(overlap_sec)))

    windows: list[dict[str, Any]] = []
    cur = 0.0
    idx = 0
    while cur < active_end_s - 0.1 or (idx == 0 and audio_sec > 0):
        idx += 1
        end = min(active_end_s, cur + win_s)
        m0 = audio_to_lecture(tl, cur)
        m1 = audio_to_lecture(tl, max(cur, end - 0.1))
        windows.append(
            {
                "id": f"W{idx:02d}",
                "kind": "content",
                "audio_start_ms": int(round(cur * 1000)),
                "audio_end_ms": int(round(end * 1000)),
                "audio_start_s": round(cur, 2),
                "audio_end_s": round(end, 2),
                "lecture_start_s": m0.get("lecture_s"),
                "lecture_end_s": m1.get("lecture_s"),
                "status": "planned",
                "notes": "",
            }
        )
        if end >= active_end_s - 0.1:
            break
        cur = max(cur + 1.0, end - ov_s)

    if skip_tail_s > 0:
        spot_start = max(0.0, audio_sec - min(skip_tail_s, 45.0))
        windows.append(
            {
                "id": f"W{idx + 1:02d}_TAIL",
                "kind": "tail_spot_check",
                "audio_start_ms": int(round(spot_start * 1000)),
                "audio_end_ms": int(round(audio_sec * 1000)),
                "audio_start_s": round(spot_start, 2),
                "audio_end_s": round(audio_sec, 2),
                "lecture_start_s": audio_to_lecture(tl, spot_start).get("lecture_s"),
                "lecture_end_s": audio_to_lecture(tl, max(0.0, audio_sec - 0.1)).get("lecture_s"),
                "status": "planned",
                "notes": f"Tail stationary={tail_stat:.1f}s, quiet={tail_quiet_s:.1f}s; spot-check before skipping.",
            }
        )

    # Identify cited slides from existing notes if present
    cited_indices: set[int] = set()
    legacy_notes = s_dir / "notes.md"
    if legacy_notes.is_file():
        md = legacy_notes.read_text(encoding="utf-8-sig")
        for m in re.finditer(r"slides/slide_(\d+)\.png", md):
            cited_indices.add(int(m.group(1)))

    rep_slides = select_representative_slides(manifest, cited_indices)
    src_fp = compute_source_fingerprint(s_dir, m_path, manifest)

    plan = {
        "schema_version": "1.0.0",
        "course": manifest.get("course", ""),
        "session": manifest.get("session", s_dir.name),
        "capture_id": capture_id,
        "source_fingerprint": src_fp,
        "audio_sec": round(audio_sec, 3),
        "duration": tl["duration"],
        "active_end_s": round(active_end_s, 2),
        "tail_skipped_s": round(skip_tail_s, 2),
        "coverage_ratio": cov["coverage_ratio"],
        "audio_coverage_ratio": cov.get("audio_coverage_ratio", cov["coverage_ratio"]),
        "visual_range": cov.get("visual_range"),
        "playable_audio_range": cov.get("playable_audio_range"),
        "video_only_ranges": cov.get("video_only_ranges", []),
        "windows": windows,
        "sheets": manifest.get("sheets") or {},
        "representative_slides": rep_slides,
        "uncovered_gaps": cov["gaps"],
    }

    if out_dir is not None:
        o_dir = Path(out_dir)
        o_dir.mkdir(parents=True, exist_ok=True)
        (o_dir / "read_plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan


def _iter_evidence_files(target_dir: Path) -> list[Path]:
    return sorted(target_dir.rglob("evidence.jsonl"))


def _iter_markdown_files(target_dir: Path) -> list[Path]:
    return sorted(p for p in target_dir.rglob("*.md") if p.is_file())


def _is_quoted_or_negated_meta(line: str, term: str) -> bool:
    """Allow explicit meta-discussion like '不写“必考”' or '降级为待核' or '待复听确认'."""
    meta_markers = (
        "旧稿",
        "原速查卡",
        "原笔记",
        "降级",
        "误写",
        "不能自动推出",
        "不可写",
        "不得写",
        "改为",
        "无依据",
        "冲突",
        "待核",
        "待确认",
        "未验证",
        "不是“必考”",
        "并非“必考”",
        "不代表“不考”",
        "不等于“必考”",
        "不等于“不考”",
        "不等于",
        "→",
    )
    if any(mm in line for mm in meta_markers):
        return True
    # Ignore code-quoted literal comparisons like `必考`
    if f"`{term}`" in line or f"“{term}”" in line or f"「{term}」" in line:
        return True
    return False


def _load_all_evidence(target_dir: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    for ef in _iter_evidence_files(target_dir):
        for lineno, raw_line in enumerate(ef.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append({"rule": "evidence_json", "file": str(ef), "line": lineno, "message": str(exc)})
                continue
            for field in REQUIRED_EVIDENCE_FIELDS:
                if field not in rec:
                    errors.append(
                        {"rule": "evidence_schema", "file": str(ef), "line": lineno, "message": f"missing field '{field}'"}
                    )
            eid = str(rec.get("id") or "")
            if not eid:
                errors.append({"rule": "evidence_id", "file": str(ef), "line": lineno, "message": "empty id"})
                continue
            if eid in by_id:
                errors.append({"rule": "evidence_duplicate_id", "file": str(ef), "line": lineno, "message": f"duplicate id '{eid}'"})
            ver = str(rec.get("verification") or "")
            if ver not in VALID_VERIFICATIONS:
                errors.append(
                    {"rule": "evidence_verification", "file": str(ef), "line": lineno, "message": f"invalid verification '{ver}'"}
                )
            rec["_file"] = str(ef)
            rec["_line"] = lineno
            by_id[eid] = rec
    return by_id, errors


def check_notes(
    target_dir: Path,
    *,
    source_root: Path | None = None,
) -> dict[str, Any]:
    """Validate pilot notes, evidence JSONL, read plans, links, claims, and active-recall layout."""
    t_dir = Path(target_dir).resolve()
    if not t_dir.is_dir():
        raise FileNotFoundError(f"Target directory not found: {t_dir}")
    # Allowed roots for relative links include target_dir and optional source_root (e.g. sessions/)
    allowed_roots = [t_dir]
    if source_root is not None:
        allowed_roots.append(Path(source_root).resolve())
    elif (t_dir.parent / "sessions").is_dir():
        allowed_roots.append((t_dir.parent / "sessions").resolve())

    ev_by_id, errors = _load_all_evidence(t_dir)
    warnings: list[dict[str, Any]] = []
    stats = {
        "evidence_records": len(ev_by_id),
        "markdown_files": 0,
        "local_links_checked": 0,
        "broken_links": 0,
        "read_plans_checked": 0,
        "unread_windows": 0,
        "strong_claim_hits": 0,
        "unbacked_strong_claims": 0,
        "stale_fingerprints": 0,
        "active_recall_blocks": 0,
    }

    # 1. Validate read_plan.json coverage & anchors
    session_meta_map: dict[str, dict[str, Any]] = {}
    for rp_path in sorted(t_dir.rglob("read_plan.json")):
        stats["read_plans_checked"] += 1
        rp = json.loads(rp_path.read_text(encoding="utf-8-sig"))
        key = f"{rp.get('course', '')}/{rp.get('session', '')}"
        session_meta_map[key] = rp
        session_meta_map[str(rp.get("session") or "")] = rp
        for win in rp.get("windows") or []:
            st = str(win.get("status") or "planned")
            if st not in ("read", "skipped_verified_silent"):
                stats["unread_windows"] += 1
                errors.append(
                    {
                        "rule": "read_plan_unread_window",
                        "file": str(rp_path),
                        "window": win.get("id"),
                        "message": f"window {win.get('id')} has status '{st}' (not read or verified silent)",
                    }
                )

    # 2. Check evidence anchor bounds & fingerprint staleness
    for eid, rec in ev_by_id.items():
        rp = session_meta_map.get(str(rec.get("session") or ""))
        if rp is not None:
            dur = float(rp.get("duration") or 0.0)
            a_sec = float(rp.get("audio_sec") or 0.0)
            for anc in rec.get("anchors") or []:
                ls = anc.get("lecture_s")
                if ls is not None and dur > 0:
                    vals = ls if isinstance(ls, list) else [ls]
                    for v in vals:
                        if float(v) < -0.5 or float(v) > dur + 5.0:
                            errors.append(
                                {
                                    "rule": "anchor_lecture_oob",
                                    "id": eid,
                                    "message": f"lecture_s={v} out of [0, {dur}]",
                                }
                            )
                au = anc.get("audio_s")
                if au is not None and a_sec > 0:
                    vals = au if isinstance(au, list) else [au]
                    for v in vals:
                        if float(v) < -0.5 or float(v) > a_sec + 2.0:
                            errors.append(
                                {
                                    "rule": "anchor_audio_oob",
                                    "id": eid,
                                    "message": f"audio_s={v} out of [0, {a_sec}]",
                                }
                            )
            rec_fp = rec.get("source_fingerprint")
            if rec_fp and rp.get("source_fingerprint") and rec_fp != rp["source_fingerprint"]:
                stats["stale_fingerprints"] += 1
                warnings.append(
                    {
                        "rule": "stale_fingerprint",
                        "id": eid,
                        "message": f"evidence fingerprint {rec_fp} != current {rp['source_fingerprint']}",
                    }
                )

    # Map solution-check slides to guard against prompt spoilers
    solution_slides: set[str] = set()
    for rec in ev_by_id.values():
        if rec.get("role") == "solution_check":
            for sr in rec.get("slide_refs") or []:
                solution_slides.add(Path(str(sr).replace("\\", "/")).name.lower())

    # 3. Validate Markdown files: links, strong claims, active-recall `<details>`
    for md_path in _iter_markdown_files(t_dir):
        name = md_path.name
        if name == "待复核.md" or "对照" in name or "勘误" in name:
            is_audit_doc = True
        else:
            is_audit_doc = False
        stats["markdown_files"] += 1
        md = md_path.read_text(encoding="utf-8-sig")
        stats["active_recall_blocks"] += md.count("<details")

        # 3a. Local link check (handles spaces & Chinese characters)
        for m in re.finditer(r"\]\(([^)]+)\)", md):
            raw = m.group(1).strip()
            if raw.startswith("http://") or raw.startswith("https://") or raw.startswith("#") or raw.startswith("mailto:"):
                continue
            target_part = unquote(raw.split("#", 1)[0]).strip()
            if not target_part or target_part.startswith("file:///"):
                continue
            stats["local_links_checked"] += 1
            resolved = (md_path.parent / target_part).resolve()
            in_bounds = any(resolved.is_relative_to(root) for root in allowed_roots)
            if not in_bounds:
                stats["broken_links"] += 1
                errors.append(
                    {
                        "rule": "link_out_of_bounds",
                        "file": str(md_path),
                        "link": target_part,
                        "message": f"link escapes allowed roots: {target_part}",
                    }
                )
            elif not resolved.is_file():
                stats["broken_links"] += 1
                errors.append(
                    {
                        "rule": "broken_link",
                        "file": str(md_path),
                        "link": target_part,
                        "message": f"missing linked file: {target_part}",
                    }
                )

        if is_audit_doc:
            continue

        # 3b. Claim-strength lint
        for lineno, line in enumerate(md.splitlines(), 1):
            for term in STRONG_CLAIM_TERMS:
                if term not in line:
                    continue
                if _is_quoted_or_negated_meta(line, term):
                    continue
                stats["strong_claim_hits"] += 1
                # Look for cited evidence ID in `[ID]` or `(ID)`
                cited_ids = [cid for cid in ev_by_id if cid in line]
                if not cited_ids:
                    stats["unbacked_strong_claims"] += 1
                    errors.append(
                        {
                            "rule": "unbacked_strong_claim",
                            "file": str(md_path),
                            "line": lineno,
                            "term": term,
                            "message": f"strong assertion '{term}' without verified evidence ID on line {lineno}",
                        }
                    )
                    continue
                ok_support = False
                for cid in cited_ids:
                    rec = ev_by_id[cid]
                    qual = str(rec.get("qualifier") or "")
                    if rec.get("verification") == "verified" and not any(q in qual for q in CONDITIONAL_QUALIFIERS):
                        ok_support = True
                        break
                if not ok_support:
                    stats["unbacked_strong_claims"] += 1
                    errors.append(
                        {
                            "rule": "overstated_strong_claim",
                            "file": str(md_path),
                            "line": lineno,
                            "term": term,
                            "cited_ids": cited_ids,
                            "message": f"strong assertion '{term}' unsupported by unconditional verified evidence {cited_ids}",
                        }
                    )

        # 3c. Active-recall spoiler check inside "先画" / prompt blocks before <details>
        if solution_slides and "先画" in md:
            for block in re.split(r"(?=\n##+ )", md):
                if "先画" in block and "<details" in block:
                    before_fold = block.split("<details", 1)[0]
                    for sn in solution_slides:
                        if sn in before_fold.lower():
                            errors.append(
                                {
                                    "rule": "prompt_solution_spoiler",
                                    "file": str(md_path),
                                    "slide": sn,
                                    "message": f"solution_check slide '{sn}' appears before <details> fold",
                                }
                            )

    # 4. Verify manual_overrides.json integrity if present
    for ov_path in sorted(t_dir.rglob("manual_overrides.json")):
        try:
            ov = json.loads(ov_path.read_text(encoding="utf-8-sig"))
            if not isinstance(ov, dict):
                errors.append({"rule": "manual_overrides_format", "file": str(ov_path), "message": "must be JSON object"})
        except Exception as exc:
            errors.append({"rule": "manual_overrides_json", "file": str(ov_path), "message": str(exc)})

    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "stats": stats,
        "errors": errors,
        "warnings": warnings,
    }
