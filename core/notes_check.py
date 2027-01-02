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
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.audit import probe_audio_deep, select_representative_slides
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
PERSONAL_STRONG_CLAIM_TERMS = (
    "必考",
    "一定会考",
    "一定考",
    "确定考",
    "绝对不考",
    "考场直接判 0 分",
    "判 0 分",
    "判零分",
    "记 0 分",
    "分值",
)
CONDITIONAL_QUALIFIERS = ("若", "如果", "假设", "通常", "一般", "预计", "暂定", "不作主体", "少考", "待确认", "待核")
PERSONAL_QUALIFIERS = CONDITIONAL_QUALIFIERS + ("老师称", "老师说", "据旧笔记", "据音频", "可能", "建议")
REQUIRED_EVIDENCE_FIELDS = ("id", "session", "capture_id", "kind", "claim", "verification", "anchors")
VALID_VERIFICATIONS = frozenset({"verified", "needs_listen", "downgraded", "unverified", "conflict", "supplemental"})
VALID_PROFILES = frozenset({"strict", "personal"})
SPOILER_TRIGGERS = ("先画", "先做", "先算", "自测", "例题")

_DETAILS_BLOCK_RE = re.compile(r"<details\b[^>]*>.*?</details>", flags=re.IGNORECASE | re.DOTALL)
_QUOTED_SPAN_RE = re.compile(r"“[^”]*”|「[^」]*」|`[^`]*`|\"[^\"]*\"")
_EXPOSED_ANSWER_RE = re.compile(
    r"(?:【自测答案】|【参考答案】|【答案】|【错解诊所】|"
    r"\*\*参考答案\*\*|\*\*自测答案\*\*|\*\*参考解答\*\*|"
    r"\*\*❌?\s*错解诊所\*\*|\*\*答案\*\*\s*[：:])"
)
_BLOAT_HEADING_RE = re.compile(
    r"^(?:#{1,6}\s+|\d+\.\s*\*\*).*(?:待核|补图清单|待补图|待复核|待确认|存疑|缺失清单)"
)
_BLOAT_BODY_RE = re.compile(
    r"(?:本节(?:无明确|未提及|未出现|无口头)|无音频考试信号|不升级为|模糊待核|待核实|需补图|"
    r"翻页笔|电话插曲|前课遗留|签到码|投屏码|mean_volume|已完整听到)"
)
_SOURCE_ANCHOR_RE = re.compile(r"\[S\d{2}\b|@\d{1,2}:\d{2}|\]\([^)]+\)")
_BODY_CITATION_RE = re.compile(
    r"\[S\d{2}\s*(?:\\?\||#|(?:\d{1,2}:\d{2}))|\]\([^)]*(?:slides/|blackboard/|_assets/|_review/|(?:ppt|bb)_sheet_)"
)
_BATCH_DRAFT_RE = re.compile(r"_S\d{2}-S\d{2}_", flags=re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"^\|[\s:\-|]+\|$")


def _is_personal_draft_md(path: Path, root: Path) -> bool:
    """Return True if a Markdown file is a draft/asset/review artifact skipped in personal checks."""
    try:
        rel_parts = set(path.relative_to(root).parts[:-1])
    except ValueError:
        rel_parts = set()
    if rel_parts & {"drafts", "_review", "_assets"}:
        return True
    if _BATCH_DRAFT_RE.search(path.name):
        return True
    return False


def _strip_details_blocks(md: str) -> str:
    """Remove complete `<details>...</details>` blocks so folded content incurs zero body penalty."""
    return _DETAILS_BLOCK_RE.sub("", md)


def _strip_quoted_spans(line: str) -> str:
    """Remove Chinese/ASCII/code quoted spans before checking strong-claim assertions."""
    return _QUOTED_SPAN_RE.sub("", line)


def _has_token_id(line: str, token: str) -> bool:
    """Match an evidence ID using identifier boundaries so `E1` never matches `E10`."""
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])", line) is not None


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
    """Allow explicit meta-discussion like '不写“必考”', '未提及“必考/不考”', or '降级为待核'."""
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
        "无明确",
        "未提及",
        "未出现",
        "未说",
        "未称",
        "不升级",
        "无法获取",
        "无法还原",
        "无音频考试信号",
        "未见",
        "并未",
        "没有明确",
        "无口头",
        "无考试",
        "不是“必考”",
        "并非“必考”",
        "不代表“不考”",
        "不等于“必考”",
        "不等于“不考”",
        "不等于",
    )
    plain = line.replace("**", "").replace("__", "")
    if any(mm in plain for mm in meta_markers):
        return True
    if re.search(r"→\s*(?:待核|待确认|降级|改为)", plain):
        return True
    # If the term only appeared inside quoted spans (including slash-grouped quotes like “必考/常考”), treat as meta.
    unquoted = _strip_quoted_spans(plain)
    if term not in unquoted:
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
    profile: str = "strict",
    include_drafts: bool = False,
    selected_files: list[Path] | None = None,
) -> dict[str, Any]:
    """Validate notes, links, active-recall folds, claims, and (in personal mode) uncertainty bloat."""
    if profile not in VALID_PROFILES:
        raise ValueError(f"Unsupported profile '{profile}'; expected one of {sorted(VALID_PROFILES)}")

    t_path = Path(target_dir).resolve()
    skipped_drafts: list[str] = []
    if selected_files is not None:
        # Keep the notes root for relative links even when only validating this run's outputs.
        t_dir = t_path.parent if t_path.is_file() else t_path
        md_files = [p.resolve() for p in selected_files]
        if any(not p.is_relative_to(t_dir) for p in md_files):
            raise ValueError("Selected notes must be inside the notes directory.")
        is_single_file = True
    elif t_path.is_file():
        is_single_file = True
        t_dir = t_path.parent
        md_files = [t_path]
    elif t_path.is_dir():
        is_single_file = False
        t_dir = t_path
        md_files = _iter_markdown_files(t_dir)
        if profile == "personal" and not include_drafts and "drafts" not in t_dir.parts:
            kept_md: list[Path] = []
            for p in md_files:
                if _is_personal_draft_md(p, t_dir):
                    try:
                        skipped_drafts.append(p.relative_to(t_dir).as_posix())
                    except ValueError:
                        skipped_drafts.append(p.name)
                else:
                    kept_md.append(p)
            md_files = kept_md
    else:
        raise FileNotFoundError(f"Target path not found: {t_path}")

    # Allowed roots for relative links include target_dir and optional/auto-discovered sessions/
    allowed_roots = [t_dir]
    if source_root is not None:
        allowed_roots.append(Path(source_root).resolve())
    else:
        for cand in (t_dir.parent / "sessions", t_dir.parent.parent / "sessions", Path(__file__).resolve().parent.parent / "sessions"):
            if cand.is_dir():
                resolved_cand = cand.resolve()
                if resolved_cand not in allowed_roots:
                    allowed_roots.append(resolved_cand)

    if not is_single_file or profile == "strict":
        ev_by_id, errors = _load_all_evidence(t_dir)
    else:
        ev_by_id, errors = {}, []
    if profile == "personal":
        # Personal study notes do not require hand-built evidence.jsonl files.
        errors = [e for e in errors if not str(e.get("rule", "")).startswith("evidence_")]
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
        "unclosed_details": 0,
        "exposed_answer_blocks": 0,
        "unanchored_strong_claims": 0,
        "uncertainty_bloat_headings": 0,
        "uncertainty_bloat_lines": 0,
        "heading_citations": 0,
        "body_citation_lines": 0,
    }

    # 1. Validate read_plan.json coverage & anchors
    session_meta_map: dict[str, dict[str, Any]] = {}
    rp_candidates = sorted(t_dir.rglob("read_plan.json")) if (not is_single_file or profile == "strict") else []
    for rp_path in rp_candidates:
        stats["read_plans_checked"] += 1
        rp = json.loads(rp_path.read_text(encoding="utf-8-sig"))
        key = f"{rp.get('course', '')}/{rp.get('session', '')}"
        session_meta_map[key] = rp
        session_meta_map[str(rp.get("session") or "")] = rp
        if profile == "strict":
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
    for md_path in md_files:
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

        # 3b. Active-recall `<details>` balance check (both profiles)
        open_cnt = len(re.findall(r"<details\b", md, flags=re.IGNORECASE))
        close_cnt = len(re.findall(r"</details>", md, flags=re.IGNORECASE))
        if open_cnt != close_cnt:
            stats["unclosed_details"] += 1
            errors.append(
                {
                    "rule": "unclosed_details",
                    "file": str(md_path),
                    "open_count": open_cnt,
                    "close_count": close_cnt,
                    "message": f"unbalanced <details> tags: {open_cnt} open vs {close_cnt} close",
                }
            )

        if profile == "strict":
            # 3c. Strict claim-strength lint (requires verified evidence ID)
            for lineno, line in enumerate(md.splitlines(), 1):
                for term in STRONG_CLAIM_TERMS:
                    if term not in line:
                        continue
                    if _is_quoted_or_negated_meta(line, term):
                        continue
                    stats["strong_claim_hits"] += 1
                    cited_ids = [cid for cid in ev_by_id if _has_token_id(line, cid)]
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
        else:
            # 3c. Personal profile: student-first warnings (folded `<details>` excluded from body checks!)
            body_md = _strip_details_blocks(md)
            body_lines = [ln for ln in body_md.splitlines() if ln.strip()]
            body_line_count = max(1, len(body_lines))
            bloat_lines_in_file = 0
            cited_lines_in_file = 0

            for lineno, line in enumerate(body_md.splitlines(), 1):
                stripped = line.strip()
                if not stripped:
                    continue

                if re.match(r"^#{1,6}\s+", stripped) and _BODY_CITATION_RE.search(stripped):
                    stats["heading_citations"] += 1
                    warnings.append(
                        {
                            "rule": "heading_citation_clutter",
                            "file": str(md_path),
                            "line": lineno,
                            "message": (
                                f"source citation/link inside heading on line {lineno} hurts readability; "
                                "move into <details> footer or omit"
                            ),
                        }
                    )

                if not _TABLE_SEP_RE.match(stripped) and _BODY_CITATION_RE.search(stripped):
                    cited_lines_in_file += 1
                    stats["body_citation_lines"] += 1

                if _EXPOSED_ANSWER_RE.search(stripped):
                    stats["exposed_answer_blocks"] += 1
                    warnings.append(
                        {
                            "rule": "exposed_answer_block",
                            "file": str(md_path),
                            "line": lineno,
                            "message": f"answer marker exposed outside <details> on line {lineno}",
                        }
                    )

                if _BLOAT_HEADING_RE.search(stripped):
                    stats["uncertainty_bloat_headings"] += 1
                    warnings.append(
                        {
                            "rule": "uncertainty_bloat_heading",
                            "file": str(md_path),
                            "line": lineno,
                            "message": f"uncertainty/audit heading in note body on line {lineno}: {stripped[:60]}",
                        }
                    )

                if _BLOAT_BODY_RE.search(stripped):
                    bloat_lines_in_file += 1
                    stats["uncertainty_bloat_lines"] += 1

                for term in PERSONAL_STRONG_CLAIM_TERMS:
                    if term not in stripped:
                        continue
                    if _is_quoted_or_negated_meta(stripped, term):
                        continue
                    has_qual = any(q in stripped for q in PERSONAL_QUALIFIERS)
                    has_anchor = bool(_SOURCE_ANCHOR_RE.search(stripped)) or any(
                        _has_token_id(stripped, cid) for cid in ev_by_id
                    )
                    if not has_qual and not has_anchor:
                        stats["unanchored_strong_claims"] += 1
                        warnings.append(
                            {
                                "rule": "unanchored_strong_claim",
                                "file": str(md_path),
                                "line": lineno,
                                "term": term,
                                "message": f"blanket claim '{term}' without source anchor or qualifier on line {lineno}",
                            }
                        )
                        break

            bloat_ratio = bloat_lines_in_file / body_line_count
            if bloat_lines_in_file >= 3 and bloat_ratio > 0.02:
                warnings.append(
                    {
                        "rule": "uncertainty_bloat_body",
                        "file": str(md_path),
                        "bloat_lines": bloat_lines_in_file,
                        "body_lines": body_line_count,
                        "ratio": round(bloat_ratio, 4),
                        "message": (
                            f"{bloat_lines_in_file}/{body_line_count} ({bloat_ratio * 100:.1f}%) "
                            "body lines are disclaimer/trivia noise; move minor gaps into one bottom <details> or omit"
                        ),
                    }
                )

            cited_ratio = cited_lines_in_file / body_line_count
            if "速查卡" in md_path.name and cited_lines_in_file >= 1:
                warnings.append(
                    {
                        "rule": "citation_clutter",
                        "file": str(md_path),
                        "cited_lines": cited_lines_in_file,
                        "body_lines": body_line_count,
                        "ratio": round(cited_ratio, 4),
                        "message": (
                            f"cheat sheet has {cited_lines_in_file} line(s) with source citations/links; "
                            "keep cheat sheets 0-link for fast scanning"
                        ),
                    }
                )
            elif cited_lines_in_file >= 8 and cited_ratio > 0.18:
                warnings.append(
                    {
                        "rule": "citation_clutter",
                        "file": str(md_path),
                        "cited_lines": cited_lines_in_file,
                        "body_lines": body_line_count,
                        "ratio": round(cited_ratio, 4),
                        "message": (
                            f"{cited_lines_in_file}/{body_line_count} ({cited_ratio * 100:.1f}%) "
                            "unfolded body lines carry source citations/links; reserve visible links for "
                            "exam-priority table & Tier-2 errata, and tuck worked-example links inside <details>"
                        ),
                    }
                )

        # 3d. Active-recall spoiler check inside prompt blocks before <details>
        if solution_slides and any(trig in md for trig in SPOILER_TRIGGERS):
            for block in re.split(r"(?=\n##+ )", md):
                if any(trig in block for trig in SPOILER_TRIGGERS) and "<details" in block:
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
        "profile": profile,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "stats": stats,
        "skipped_drafts": skipped_drafts,
        "errors": errors,
        "warnings": warnings,
    }
