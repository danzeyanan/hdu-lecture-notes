"""Pure-stdlib post-processor that links compact note citations to local HD slides, boards & review.html."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.audit import _discover_session_names, resolve_audio_path, resolve_session_relpath
from core.timeline import build_timeline, generate_review_html, lecture_to_audio, load_session_manifest

# Code/math/HTML spans that must NEVER be inspected or rewritten.
_NON_LINK_PROTECTED_RE = re.compile(
    r"(```[\s\S]*?```|~~~[\s\S]*?~~~|\$\$[\s\S]*?\$\$|\$(?:\\.|[^$\n])+\$|`[^`\n]+`|<[^>]+>)"
)
# Protected Markdown regions including existing Markdown links/images (used during fresh-tag rewrites).
_PROTECTED_RE = re.compile(
    r"(```[\s\S]*?```|~~~[\s\S]*?~~~|\$\$[\s\S]*?\$\$|\$(?:\\.|[^$\n])+\$|`[^`\n]+`|"
    r"!?\[[^\]]*\]\([^)]+\)|<[^>]+>)"
)
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")
_HEADING_SESSION_RE = re.compile(r"^#{1,6}\s+.*?\b(S\d{2})\b", flags=re.IGNORECASE)
_BATCH_DRAFT_RE = re.compile(r"_S\d{2}-S\d{2}_", flags=re.IGNORECASE)

# Standardized shorthand (Stage 1 / Stage 2 templates; supports optional `\|` escape inside Markdown tables)
_SHORTHAND_FULL_RE = re.compile(
    r"\[(?P<s>S\d{2})\\?\|(?P<k>[PB])(?P<idx>\d{1,3})\\?\|(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)\]",
    flags=re.IGNORECASE,
)
_SHORTHAND_ASSET_RE = re.compile(r"\[(?P<s>S\d{2})\\?\|(?P<k>[PB])(?P<idx>\d{1,3})\]", flags=re.IGNORECASE)
_SHORTHAND_TIME_RE = re.compile(r"\[(?P<s>S\d{2})\\?\|(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)\]", flags=re.IGNORECASE)

# Legacy Gemini citation patterns (safe, unambiguous tile/time refs only)
_LEGACY_TIME_RE = re.compile(
    r"\[(?P<s>S\d{2})\s+(?P<ts>\d{1,2}:\d{2}(?::\d{2})?)(?:[–-]\d{1,2}:\d{2}(?::\d{2})?)?\]",
    flags=re.IGNORECASE,
)
_LEGACY_SLIDE_RE = re.compile(r"\[(?P<s>S\d{2})\s+#(?P<idx>\d{1,3})\]", flags=re.IGNORECASE)
_SHEET_FILE_RE = re.compile(r"(?P<s>S\d{2})_(?P<kind>ppt|bb)_sheet_(?P<num>\d{2})\.png", flags=re.IGNORECASE)

# Section-scoped tile refs (NEVER matches bare space-separated `slide 18` / `slides 18-19`!)
_SCOPED_PPT_RE = re.compile(r"\bPPT\s*#(?P<idx>\d{1,3})\b")
_SCOPED_BB_RE = re.compile(r"\bBB#(?P<idx>\d{1,3})\b")
_SCOPED_SLIDE_US_RE = re.compile(r"\bslide_(?P<idx>\d{1,3})(?:\.png)?\b")

_SESSION_SLIDE_TARGET_RE = re.compile(
    r"(?:^|/)(?P<s>S\d{2,})(?:/runs/[^/\s]+)?/slides/slide_(?P<idx>\d+)\.png$",
    flags=re.IGNORECASE,
)
_SESSION_BB_TARGET_RE = re.compile(
    r"(?:^|/)(?P<s>S\d{2,})(?:/runs/[^/\s]+)?/blackboard/bb_(?P<idx>\d+)(?:_enhanced|_raw)?\.png$",
    flags=re.IGNORECASE,
)
_ASSET_SUFFIX = r"(?:-[0-9a-f]{12})?\.png"
_ASSET_SLIDE_NAME_RE = re.compile(rf"^(?P<s>S\d{{2,}})_slide_(?P<idx>\d+){_ASSET_SUFFIX}$", re.IGNORECASE)
_ASSET_BB_NAME_RE = re.compile(rf"^(?P<s>S\d{{2,}})_bb_(?P<idx>\d+)(?:_enhanced|_raw)?{_ASSET_SUFFIX}$", re.IGNORECASE)
_REVIEW_HTML_TARGET_RE = re.compile(r"(?:^|/)_review/(?:(?P<course>[^/]+)/)?(?P<s>S\d{2,})_review\.html$", flags=re.IGNORECASE)
_DETACH_LABEL_SESSION_TS_RE = re.compile(r"^(?P<s>S\d{2,})\s*▶?\s*(?P<ts>\d{1,2}:\d{2}(?::\d{2})?(?:[–-]\d{1,2}:\d{2}(?::\d{2})?)?)$", flags=re.IGNORECASE)


def _is_silent_manifest(manifest: dict[str, Any]) -> bool:
    """Return True if a session has no usable speech audio (empty-room skip or near-silent peak)."""
    if str(manifest.get("stop_reason") or "") == "empty_room_skipped":
        return True
    peak = (manifest.get("audio") or {}).get("max_rms")
    return peak is not None and float(peak) < 20.0


def _strip_non_link_protected(text: str) -> str:
    """Remove code blocks, math, inline code, and raw HTML tags before scanning links."""
    return _NON_LINK_PROTECTED_RE.sub("", text)


def _markdown_targets(root: Path) -> Iterator[tuple[Path, Path]]:
    """Read explicit local links in every note, even drafts and copies excluded from rewriting."""
    for doc in root.rglob("*.md"):
        if doc.is_symlink() or not doc.is_file():
            continue
        text = _strip_non_link_protected(doc.read_text(encoding="utf-8-sig"))
        for match in _MD_LINK_RE.finditer(text):
            raw = unquote(match[3].split("#", 1)[0]).strip().replace("\\", "/")
            if raw and "://" not in raw and not raw.startswith(("//", "mailto:")):
                yield doc, Path(os.path.abspath(doc.parent / raw))


def _parse_asset_target(raw_target: str, course_name: str = "") -> tuple[str, str, int] | None:
    """Parse a session or `_assets/` image link target into `(Sxx, 'P'|'B', index)`."""
    clean = unquote(raw_target.split("#", 1)[0]).replace("\\", "/").strip()
    if not clean or clean.startswith(("http://", "https://", "file://", "mailto:")):
        return None
    m = _SESSION_SLIDE_TARGET_RE.search(clean)
    if m:
        return (m.group("s").upper(), "P", int(m.group("idx")))
    m = _SESSION_BB_TARGET_RE.search(clean)
    if m:
        return (m.group("s").upper(), "B", int(m.group("idx")))
    if "_assets/" in clean:
        base = clean.rsplit("/", 1)[-1]
        if course_name:
            seg = f"_assets/{course_name}/"
            if seg not in clean:
                return None
        m = _ASSET_SLIDE_NAME_RE.match(base)
        if m:
            return (m.group("s").upper(), "P", int(m.group("idx")))
        m = _ASSET_BB_NAME_RE.match(base)
        if m:
            return (m.group("s").upper(), "B", int(m.group("idx")))
    return None


def _detach_review_label(label: str) -> str:
    """Turn a `_review/` link label into a clean plain-text time anchor."""
    raw = label.strip()
    if raw.startswith("▶"):
        return raw.lstrip("▶").strip()
    m = _DETACH_LABEL_SESSION_TS_RE.match(raw)
    if m:
        return f"[{m.group('s').upper()} {m.group('ts')}]"
    cleaned = raw.replace("▶", "").strip()
    return f"[{cleaned}]" if cleaned else ""


def referenced_slide_indices(run_dir: Path) -> set[int]:
    """Read citation numbers only. Never open paths obtained from Markdown."""
    session = run_dir.parent.parent if run_dir.parent.name == "runs" else run_dir
    course = session.parent
    sid = re.escape(session.name)
    cname = re.escape(course.name)
    # Legacy per-session notes also cite bare filenames and continuous ranges.
    local = {run_dir / "notes.md", session / "notes.md"}
    documents = set(course.glob("*.md")) | local
    if course.parent.name == "sessions":
        notes = course.parent.parent / "notes"
        for base in (notes, notes / "drafts", notes / course.name):
            documents.update(p for p in base.glob("*.md") if base.name == course.name or p.name.startswith(course.name))

    scoped = re.compile(
        rf"(?:\[{sid}(?:\|P|\s+(?:P|#))|(?:^|[/ (]){sid}/(?:runs/[^/\s]+/)?slides/slide_|_assets/{cname}/{sid}_slide_)(\d+)\b",
        re.IGNORECASE | re.MULTILINE,
    )
    filenames = re.compile(
        r"(?:slide_|#)(\d{1,5})\b(?:\.png)?"
        r"(?:[ \t\x60\]]*[–—~～至-][ \t\x60\[]*(?:slides/)?(?:slide_|#)?(\d{1,5})\b)?",
        re.IGNORECASE,
    )
    found: set[int] = set()
    for path in documents:
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_text(encoding="utf-8-sig").replace("\\|", "|").replace("\\", "/")
        found.update(int(m[1]) for m in scoped.finditer(text))
        if path in local:
            # Collapse [slide_01.png](slides/slide_01.png) before parsing spans.
            labels = re.sub(r"\]\([^)]+\)", "]", text)
            for m in filenames.finditer(labels):
                first = int(m[1])
                last = int(m[2] or first)
                found.update(range(first, max(first, last) + 1))
            found.update(int(x) for x in re.findall(r"slides/slide_(\d+)\.png", text, re.IGNORECASE))
    return found


def referenced_assets_for_course(
    notes_dir: Path | None, course_dir: Path, *, include_links: bool = True
) -> dict[str, Any]:
    """Scan both `notes/` and legacy in-course `*.md` notes for cited slides, boards, and links."""
    c_dir = Path(course_dir).resolve()
    c_name = c_dir.name
    n_dir = Path(notes_dir).resolve() if notes_dir is not None else None

    slides: dict[str, set[int]] = {}
    blackboard: dict[str, set[int]] = {}
    review_sessions: set[str] = set()
    session_link_files: set[str] = set()
    linked_paths: set[Path] = set()
    referenced_run_ids: dict[str, set[str]] = {}
    unresolved_asset_tags: list[str] = []
    in_course_md_files = sorted(str(p) for p in c_dir.rglob("*.md") if p.is_file() and not p.is_symlink())
    course_notes_in_notes_dir: list[Path] = []
    final_notes_in_notes_dir: list[Path] = []

    if n_dir is not None and n_dir.is_dir():
        for base in (n_dir, n_dir / "drafts", n_dir / c_name):
            if not base.is_dir():
                continue
            for p in sorted(base.glob("*.md")):
                if not p.is_file() or p.is_symlink() or p.stem.endswith("_linked"):
                    continue
                if "_review" in p.parts or "_assets" in p.parts:
                    continue
                if base.name != c_name and not p.name.startswith(c_name):
                    continue
                course_notes_in_notes_dir.append(p)
                if base.name != "drafts" and not _BATCH_DRAFT_RE.search(p.name):
                    final_notes_in_notes_dir.append(p)

    # Also inspect legitimate session dirs inside course_dir (excluding throwaway test dirs)
    session_names = _discover_session_names(c_dir) if c_dir.is_dir() else []
    legacy_local_notes: dict[str, list[Path]] = {}
    for s_name in session_names:
        s_dir = c_dir / s_name
        local_list: list[Path] = []
        if (s_dir / "notes.md").is_file() and not (s_dir / "notes.md").is_symlink():
            local_list.append(s_dir / "notes.md")
        runs_dir = s_dir / "runs"
        if runs_dir.is_dir():
            for rn in sorted(runs_dir.glob("*/notes.md")):
                if rn.is_file() and not rn.is_symlink():
                    local_list.append(rn)
        if local_list:
            legacy_local_notes[s_name.upper()] = local_list

    top_level_course_md = [
        p for p in sorted(c_dir.glob("*.md")) if p.is_file() and not p.is_symlink()
    ] if c_dir.is_dir() else []

    all_global_docs = list(dict.fromkeys(course_notes_in_notes_dir + top_level_course_md))

    # Regexes for shorthand & explicit links across global docs
    cname_esc = re.escape(c_name)
    global_slide_ref_re = re.compile(
        rf"(?:\[(S\d{{2,}})(?:\\?\|P|\s+(?:P|#))(\d+)\b"
        rf"|(?:^|[/ (])(S\d{{2,}})/(?:runs/[^/\s]+/)?slides/slide_(\d+)\.png"
        rf"|_assets/{cname_esc}/(S\d{{2,}})_slide_(\d+){_ASSET_SUFFIX})",
        re.IGNORECASE | re.MULTILINE,
    )
    global_bb_ref_re = re.compile(
        rf"(?:\[(S\d{{2,}})\\?\|B(\d+)\b"
        rf"|(?:^|[/ (])(S\d{{2,}})/(?:runs/[^/\s]+/)?blackboard/bb_(\d+)(?:_enhanced|_raw)?\.png"
        rf"|_assets/{cname_esc}/(S\d{{2,}})_bb_(\d+)(?:_enhanced|_raw)?{_ASSET_SUFFIX})",
        re.IGNORECASE | re.MULTILINE,
    )
    range_filename_re = re.compile(
        r"(?:slide_|#)(\d{1,5})\b(?:\.png)?"
        r"(?:[ \t\x60\]]*[–—~～至-][ \t\x60\[]*(?:slides/)?(?:slide_|#)?(\d{1,5})\b)?",
        re.IGNORECASE,
    )

    for doc in all_global_docs:
        raw_text = doc.read_text(encoding="utf-8-sig")
        norm_text = raw_text.replace("\\|", "|").replace("\\", "/")
        for m in global_slide_ref_re.finditer(norm_text):
            s_key = (m.group(1) or m.group(3) or m.group(5)).upper()
            idx = int(m.group(2) or m.group(4) or m.group(6))
            slides.setdefault(s_key, set()).add(idx)
        for m in global_bb_ref_re.finditer(norm_text):
            s_key = (m.group(1) or m.group(3) or m.group(5)).upper()
            idx = int(m.group(2) or m.group(4) or m.group(6))
            blackboard.setdefault(s_key, set()).add(idx)

        if doc in final_notes_in_notes_dir:
            parts = _PROTECTED_RE.split(raw_text)
            for pi in range(0, len(parts), 2):
                seg = parts[pi]
                if not seg:
                    continue
                for pat in (_SHORTHAND_FULL_RE, _SHORTHAND_ASSET_RE, _LEGACY_SLIDE_RE):
                    for um in pat.finditer(seg):
                        unresolved_asset_tags.append(f"{doc.name}:{um.group(0)}")

    # A file name can scope shorthand citations, but never determines which links survive cleanup.
    if include_links:
        for base in (n_dir, c_dir):
            if base is None or not base.is_dir():
                continue
            for doc, target in _markdown_targets(base):
                linked_paths.add(target)
                if target.is_relative_to(c_dir):
                    session_link_files.add(str(doc))
                    parts = target.relative_to(c_dir).parts
                    if len(parts) >= 3 and parts[1] == "runs":
                        referenced_run_ids.setdefault(parts[0].upper(), set()).add(parts[2])
                rm = _REVIEW_HTML_TARGET_RE.search(target.as_posix())
                if rm and (rm["course"] == c_name or (not rm["course"] and doc in course_notes_in_notes_dir)):
                    review_sessions.add(rm["s"].upper())

    # Legacy per-session notes inside course_dir/Sxx/notes.md
    for s_key, local_files in legacy_local_notes.items():
        for doc in local_files:
            text = doc.read_text(encoding="utf-8-sig").replace("\\|", "|").replace("\\", "/")
            labels = re.sub(r"\]\([^)]+\)", "]", text)
            for m in range_filename_re.finditer(labels):
                first = int(m.group(1))
                last = int(m.group(2) or first)
                for n in range(first, max(first, last) + 1):
                    slides.setdefault(s_key, set()).add(n)
            for x in re.findall(r"slides/slide_(\d+)\.png", text, re.IGNORECASE):
                slides.setdefault(s_key, set()).add(int(x))
            for x in re.findall(r"blackboard/bb_(\d+)(?:_enhanced|_raw)?\.png", text, re.IGNORECASE):
                blackboard.setdefault(s_key, set()).add(int(x))

    # Exclude throwaway test dirs when counting substantive in-course notes for `slim` check
    substantive_in_course = [
        p for p in in_course_md_files
        if not any(re.match(r"^S\d+.*test", part, re.IGNORECASE) for part in Path(p).relative_to(c_dir).parts[:-1])
    ]

    return {
        "course": c_name,
        "slides": slides,
        "blackboard": blackboard,
        "review_sessions": review_sessions,
        "session_link_files": sorted(session_link_files),
        "linked_paths": linked_paths,
        "referenced_run_ids": referenced_run_ids,
        "unresolved_asset_tags": sorted(set(unresolved_asset_tags)),
        "in_course_md_files": in_course_md_files,
        "substantive_in_course_md_files": substantive_in_course,
        "notes_dir_files": [str(p) for p in course_notes_in_notes_dir],
        "final_notes_dir_files": [str(p) for p in final_notes_in_notes_dir],
        "note_files_found": len(course_notes_in_notes_dir) + len(substantive_in_course),
    }


def _parse_ts_sec(ts: str) -> float:
    parts = [int(p) for p in ts.strip().split(":")]
    if len(parts) == 3:
        return float(parts[0] * 3600 + parts[1] * 60 + parts[2])
    if len(parts) == 2:
        return float(parts[0] * 60 + parts[1])
    return float(parts[0])


def _rel_posix(target: Path, base_dir: Path) -> str:
    return os.path.relpath(target, base_dir).replace("\\", "/")


def _load_session_index(course_dir: Path) -> dict[str, dict[str, Any]]:
    idx_map: dict[str, dict[str, Any]] = {}
    for s_name in _discover_session_names(course_dir):
        s_dir = course_dir / s_name
        try:
            manifest, m_path, _ = load_session_manifest(s_dir)
        except (FileNotFoundError, ValueError):
            continue
        run_dir = m_path.parent
        tl = build_timeline(manifest)
        slides_map: dict[int, Path] = {}
        slides_for_html: list[dict[str, Any]] = []
        for sl in manifest.get("slides") or []:
            s_idx = int(sl.get("index", 0))
            sp, _ = resolve_session_relpath(run_dir, str(sl.get("path") or ""))
            if sp is not None and sp.is_file():
                slides_map[s_idx] = sp
            slides_for_html.append(
                {
                    "index": s_idx,
                    "t_start": sl.get("t_start", 0.0),
                    "t_end": sl.get("t_end", 0.0),
                    "raw_path": sp,
                }
            )
        bb_map: dict[int, Path] = {}
        bb_for_html: list[dict[str, Any]] = []
        for bb in manifest.get("blackboard") or []:
            b_idx = int(bb.get("index", 0))
            bb_rel = str(bb.get("enhanced_path") or bb.get("path") or bb.get("raw_path") or "")
            bp, _ = resolve_session_relpath(run_dir, bb_rel)
            if bp is not None and bp.is_file():
                bb_map[b_idx] = bp
            bb_t0 = float(bb.get("t_start") if bb.get("t_start") is not None else (bb.get("lecture_ts") or 0.0))
            bb_t1 = float(bb.get("t_end") if bb.get("t_end") is not None else bb_t0)
            bb_for_html.append(
                {
                    "index": b_idx,
                    "t_start": bb_t0,
                    "t_end": bb_t1,
                    "raw_path": bp,
                }
            )
        sheets_map: dict[tuple[str, str], Path] = {}
        sheets_dir = run_dir / "sheets"
        if sheets_dir.is_dir():
            for kind in ("ppt", "bb"):
                for sp in sheets_dir.glob(f"{kind}_sheet_*.png"):
                    m_num = re.search(r"_(\d+)\.png$", sp.name)
                    if m_num:
                        sheets_map[(kind, m_num.group(1))] = sp
        audio_path = resolve_audio_path(run_dir, manifest)
        idx_map[s_name.upper()] = {
            "name": s_name,
            "manifest": manifest,
            "run_dir": run_dir,
            "timeline": tl,
            "slides": slides_map,
            "blackboard": bb_map,
            "sheets": sheets_map,
            "slides_for_html": slides_for_html,
            "bb_for_html": bb_for_html,
            "audio_path": audio_path,
        }
    return idx_map


def _resolve_audio_s(entry: dict[str, Any], lecture_s: float) -> float | None:
    manifest = entry["manifest"]
    if _is_silent_manifest(manifest):
        return None
    audio_info = manifest.get("audio") or {}
    audio_sec = float(audio_info.get("audio_sec") or 0.0)
    if audio_sec <= 0 or entry.get("audio_path") is None:
        return None
    tl = entry["timeline"]
    hits = lecture_to_audio(tl, lecture_s)
    if hits:
        return max(0.0, min(audio_sec, float(hits[0]["audio_s"])))
    duration = float(tl.get("duration") or manifest.get("duration") or audio_sec)
    eff_speed = max(0.5, float(manifest.get("effective_speed") or 1.0))
    if 0.0 <= lecture_s <= max(duration, audio_sec) + 20.0:
        return max(0.0, min(audio_sec, round(lecture_s / eff_speed, 2)))
    return None


def _write_review_html(
    entry: dict[str, Any],
    review_dir: Path,
    *,
    cited_only: bool,
    cited_slide_ids: set[int],
    cited_bb_ids: set[int],
    bundled_slides: dict[int, Path],
    bundled_boards: dict[int, Path],
) -> Path | None:
    if entry.get("audio_path") is None or _is_silent_manifest(entry["manifest"]):
        return None
    s_name = entry["name"]
    out_html = review_dir / f"{s_name}_review.html"
    review_dir.mkdir(parents=True, exist_ok=True)

    slides_html = []
    for sl in entry["slides_for_html"]:
        idx = int(sl["index"])
        if cited_only and idx not in cited_slide_ids:
            continue
        target_p = bundled_slides.get(idx) or sl["raw_path"]
        slides_html.append(
            {
                "index": idx,
                "t_start": sl["t_start"],
                "t_end": sl["t_end"],
                "rel_path": _rel_posix(target_p, review_dir) if target_p else "",
            }
        )
    bb_html = []
    for bb in entry["bb_for_html"]:
        idx = int(bb["index"])
        if cited_only and idx not in cited_bb_ids:
            continue
        target_p = bundled_boards.get(idx) or bb["raw_path"]
        bb_html.append(
            {
                "index": idx,
                "t_start": bb["t_start"],
                "t_end": bb["t_end"],
                "rel_path": _rel_posix(target_p, review_dir) if target_p else "",
            }
        )
    sub_note = "仅列出讲义引用页；上方仍支持按任意 MM:SS 定位" if cited_only else ""
    generate_review_html(
        session_meta={"course": entry["manifest"].get("course", ""), "session": s_name},
        timeline=entry["timeline"],
        out_path=out_html,
        audio_rel_path=_rel_posix(entry["audio_path"], review_dir),
        slides=slides_html,
        blackboard=bb_html,
        subtitle_note=sub_note,
    )
    return out_html


def _collect_md_files(notes_path: Path, *, course_name: str = "") -> list[Path]:
    p = notes_path.resolve()
    if p.is_file():
        return [p]
    if not p.is_dir():
        raise FileNotFoundError(f"Notes path not found: {p}")
    in_drafts_root = p.name == "drafts"
    out: list[Path] = []
    for f in sorted(p.rglob("*.md")):
        if not f.is_file() or f.is_symlink():
            continue
        if f.stem.endswith("_linked"):
            continue
        try:
            rel_parts = set(f.relative_to(p).parts[:-1])
        except ValueError:
            rel_parts = set()
        if rel_parts & {"drafts", "_review", "_assets"}:
            continue
        if "速查卡" in f.name:
            continue
        if not in_drafts_root and _BATCH_DRAFT_RE.search(f.name):
            continue
        if course_name and f.parent.name != course_name and not f.name.startswith(course_name):
            continue
        out.append(f)
    return out


def link_notes(
    notes_path: Path,
    course_dir: Path,
    *,
    review_dir: Path | None = None,
    in_place: bool = False,
    bundle_assets: bool = False,
    assets_dir: Path | None = None,
    detach_audio: bool = False,
    cited_only_review: bool = True,
    prune_stale_reviews: bool = True,
) -> dict[str, Any]:
    """Rewrite safe citation tags in Markdown notes into local HD slide/board and review.html#t= links."""
    n_path = Path(notes_path).resolve()
    c_dir = Path(course_dir).resolve()
    if not c_dir.is_dir():
        raise FileNotFoundError(f"Course directory not found: {c_dir}")

    course_filter = c_dir.name if n_path.is_dir() else ""
    md_files = _collect_md_files(n_path, course_name=course_filter)
    base_notes_dir = n_path.parent if n_path.is_file() else n_path
    r_dir = Path(review_dir).resolve() if review_dir is not None else (base_notes_dir / "_review" / c_dir.name)
    a_dir = Path(assets_dir).resolve() if assets_dir is not None else (base_notes_dir / "_assets" / c_dir.name)
    session_idx = _load_session_index(c_dir)

    cited_slides: dict[str, set[int]] = {}
    cited_boards: dict[str, set[int]] = {}
    cited_review_sessions: set[str] = set()
    bundled_slides: dict[str, dict[int, Path]] = {}
    bundled_boards: dict[str, dict[int, Path]] = {}
    bundled_paths: set[Path] = set()

    total_links = 0
    skipped_missing = 0
    audio_links_detached = 0
    outputs: list[str] = []

    @cache
    def _digest(path: Path) -> str:
        with path.open("rb") as fp:
            return hashlib.file_digest(fp, "sha256").hexdigest()

    def _track_bundle(s_key: str, kind: str, idx_num: int, path: Path) -> None:
        bundled_paths.add(path)
        # The review timeline belongs to the active run. A historical citation may have the same index.
        entry = session_idx.get(s_key)
        if entry:
            current = entry["slides" if kind == "P" else "blackboard"].get(idx_num)
            if current is not None and _digest(current) != _digest(path):
                return
        target_map = bundled_slides if kind == "P" else bundled_boards
        target_map.setdefault(s_key, {})[idx_num] = path

    def _bundle_asset(s_key: str, kind: str, idx_num: int, src_path: Path) -> Path:
        if not bundle_assets:
            return src_path
        variant = "raw" if src_path.stem.lower().endswith("_raw") else "enhanced"
        stem = f"{s_key}_slide_{idx_num:02d}" if kind == "P" else f"{s_key}_bb_{idx_num:02d}_{variant}"
        a_dir.mkdir(parents=True, exist_ok=True)
        dst = a_dir / f"{stem}.png"
        if dst.is_file() and _digest(dst) != _digest(src_path):
            dst = a_dir / f"{stem}-{_digest(src_path)[:12]}.png"
        if dst.is_file():
            if _digest(dst) != _digest(src_path):
                raise FileExistsError(f"Conflicting bundled asset: {dst}")
        else:
            with src_path.open("rb") as src, dst.open("xb") as out:
                shutil.copyfileobj(src, out)
        _track_bundle(s_key, kind, idx_num, dst)
        return dst

    def _record_asset(s_key: str, kind: str, idx_num: int) -> None:
        if kind == "P":
            cited_slides.setdefault(s_key, set()).add(idx_num)
        else:
            cited_boards.setdefault(s_key, set()).add(idx_num)

    def _review_link_target(s_name: str, md_dir: Path) -> str:
        return _rel_posix(r_dir / f"{s_name}_review.html", md_dir)

    def _rewrite_file(md_file: Path) -> None:
        nonlocal total_links, skipped_missing, audio_links_detached
        text = md_file.read_text(encoding="utf-8-sig")
        md_dir = md_file.parent
        current_session: str | None = None
        new_lines: list[str] = []
        file_links = 0

        def _rewrite_existing_link(m: re.Match[str]) -> str:
            nonlocal skipped_missing, audio_links_detached
            bang, label, raw_target = m.group(1), m.group(2), m.group(3)
            clean_target = raw_target.strip()
            if clean_target.startswith(("http://", "https://", "#", "mailto:")):
                return m.group(0)

            target_path_part = unquote(clean_target.split("#", 1)[0]).replace("\\", "/")
            frag = clean_target.split("#", 1)[1] if "#" in clean_target else ""

            # Case 1: existing _review/<course>/Sxx_review.html link
            rm = _REVIEW_HTML_TARGET_RE.search(target_path_part)
            if rm:
                rc = rm.group("course")
                if not rc or rc == c_dir.name:
                    s_key = rm.group("s").upper()
                    entry = session_idx.get(s_key)
                    if detach_audio or (entry is not None and _is_silent_manifest(entry["manifest"])):
                        audio_links_detached += 1
                        return _detach_review_label(label)
                    if entry is not None and entry.get("audio_path") is not None:
                        cited_review_sessions.add(s_key)
                    return m.group(0)

            # Case 2: existing session image link OR existing bundled _assets/ link
            parsed = _parse_asset_target(clean_target, c_dir.name)
            if parsed is not None:
                s_key, kind, idx_num = parsed
                bundled = "_assets/" in target_path_part
                src = (md_dir / target_path_part).resolve()
                if not src.is_relative_to(a_dir if bundled else c_dir):
                    return m.group(0)
                if not src.is_file():
                    skipped_missing += 1
                    return m.group(0)
                _record_asset(s_key, kind, idx_num)
                if bundled:
                    _track_bundle(s_key, kind, idx_num, src)
                elif bundle_assets:
                    dst = _bundle_asset(s_key, kind, idx_num, src)
                    new_rel = _rel_posix(dst, md_dir)
                    new_target = f"{new_rel}#{frag}" if frag else new_rel
                    return f"{bang}[{label}]({new_target})"

            return m.group(0)

        def _rewrite_plain(seg: str) -> str:
            nonlocal file_links, skipped_missing

            def _repl_full(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                kind = m.group("k").upper()
                idx_num = int(m.group("idx"))
                ts = m.group("ts")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                asset_map = entry["slides"] if kind == "P" else entry["blackboard"]
                asset_p = asset_map.get(idx_num)
                lec_s = _parse_ts_sec(ts)
                audio_s = None if detach_audio else _resolve_audio_s(entry, lec_s)
                parts: list[str] = []
                if asset_p is not None:
                    _record_asset(s_key, kind, idx_num)
                    out_asset = _bundle_asset(s_key, kind, idx_num, asset_p)
                    parts.append(f"[{s_key} {kind}{idx_num:02d}]({_rel_posix(out_asset, md_dir)})")
                    file_links += 1
                else:
                    skipped_missing += 1
                    # Never silently downgrade missing assets to plain text during detach/bundle.
                    if detach_audio or audio_s is None:
                        return m.group(0)
                    if bundle_assets:
                        parts.append(f"[{s_key}|{kind}{idx_num:02d}]")
                    else:
                        parts.append(f"{s_key} {kind}{idx_num:02d}")
                if audio_s is not None:
                    cited_review_sessions.add(s_key)
                    parts.append(f"[▶{ts}]({_review_link_target(entry['name'], md_dir)}#t={audio_s:.2f})")
                    file_links += 1
                else:
                    if not detach_audio and not _is_silent_manifest(entry["manifest"]):
                        skipped_missing += 1
                    parts.append(ts)
                return " · ".join(parts)

            def _repl_asset(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                kind = m.group("k").upper()
                idx_num = int(m.group("idx"))
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                asset_p = (entry["slides"] if kind == "P" else entry["blackboard"]).get(idx_num)
                if asset_p is None:
                    skipped_missing += 1
                    return m.group(0)
                _record_asset(s_key, kind, idx_num)
                out_asset = _bundle_asset(s_key, kind, idx_num, asset_p)
                file_links += 1
                return f"[{s_key} {kind}{idx_num:02d}]({_rel_posix(out_asset, md_dir)})"

            def _repl_time(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                ts = m.group("ts")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                if detach_audio or _is_silent_manifest(entry["manifest"]):
                    return f"[{s_key} {ts}]"
                audio_s = _resolve_audio_s(entry, _parse_ts_sec(ts))
                if audio_s is None:
                    skipped_missing += 1
                    return m.group(0)
                cited_review_sessions.add(s_key)
                file_links += 1
                return f"[{s_key} ▶{ts}]({_review_link_target(entry['name'], md_dir)}#t={audio_s:.2f})"

            def _repl_legacy_time(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                ts = m.group("ts")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                if detach_audio or _is_silent_manifest(entry["manifest"]):
                    return m.group(0)
                audio_s = _resolve_audio_s(entry, _parse_ts_sec(ts))
                if audio_s is None:
                    skipped_missing += 1
                    return m.group(0)
                cited_review_sessions.add(s_key)
                file_links += 1
                return f"[{m.group(0)[1:-1]}]({_review_link_target(entry['name'], md_dir)}#t={audio_s:.2f})"

            def _repl_legacy_slide(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                idx_num = int(m.group("idx"))
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                sp = entry["slides"].get(idx_num)
                if sp is None:
                    skipped_missing += 1
                    return m.group(0)
                _record_asset(s_key, "P", idx_num)
                out_asset = _bundle_asset(s_key, "P", idx_num, sp)
                file_links += 1
                return f"[{m.group(0)[1:-1]}]({_rel_posix(out_asset, md_dir)})"

            def _repl_sheet(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                kind = m.group("kind").lower()
                num = m.group("num")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                sp = entry["sheets"].get((kind, num))
                if sp is None:
                    skipped_missing += 1
                    return m.group(0)
                file_links += 1
                return f"[{m.group(0)}]({_rel_posix(sp, md_dir)})"

            def _apply_scoped(chunk: str) -> str:
                if not current_session or current_session not in session_idx:
                    return chunk
                entry = session_idx[current_session]
                s_key = current_session

                def _sc_ppt(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    idx_num = int(m.group("idx"))
                    sp = entry["slides"].get(idx_num)
                    if sp is None:
                        skipped_missing += 1
                        return m.group(0)
                    _record_asset(s_key, "P", idx_num)
                    out_asset = _bundle_asset(s_key, "P", idx_num, sp)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(out_asset, md_dir)})"

                def _sc_bb(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    idx_num = int(m.group("idx"))
                    bp = entry["blackboard"].get(idx_num)
                    if bp is None:
                        skipped_missing += 1
                        return m.group(0)
                    _record_asset(s_key, "B", idx_num)
                    out_asset = _bundle_asset(s_key, "B", idx_num, bp)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(out_asset, md_dir)})"

                def _sc_slide_us(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    idx_num = int(m.group("idx"))
                    sp = entry["slides"].get(idx_num)
                    if sp is None:
                        skipped_missing += 1
                        return m.group(0)
                    _record_asset(s_key, "P", idx_num)
                    out_asset = _bundle_asset(s_key, "P", idx_num, sp)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(out_asset, md_dir)})"

                sub_parts = _PROTECTED_RE.split(chunk)
                for i in range(0, len(sub_parts), 2):
                    if sub_parts[i]:
                        s = _SCOPED_PPT_RE.sub(_sc_ppt, sub_parts[i])
                        s = _SCOPED_BB_RE.sub(_sc_bb, s)
                        s = _SCOPED_SLIDE_US_RE.sub(_sc_slide_us, s)
                        sub_parts[i] = s
                return "".join(sub_parts)

            cur = seg
            for pat, fn in (
                (_SHORTHAND_FULL_RE, _repl_full),
                (_SHORTHAND_ASSET_RE, _repl_asset),
                (_SHORTHAND_TIME_RE, _repl_time),
                (_LEGACY_TIME_RE, _repl_legacy_time),
                (_LEGACY_SLIDE_RE, _repl_legacy_slide),
                (_SHEET_FILE_RE, _repl_sheet),
            ):
                parts = _PROTECTED_RE.split(cur)
                for i in range(0, len(parts), 2):
                    if parts[i]:
                        parts[i] = pat.sub(fn, parts[i])
                cur = "".join(parts)
            return _apply_scoped(cur)

        # Pass 1: inspect existing Markdown links outside code/math/HTML, then rewrite plain tags.
        fence_re = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)")
        for chunk_idx, chunk in enumerate(fence_re.split(text)):
            if chunk_idx % 2 == 1:
                new_lines.append(chunk)
                continue
            for line in chunk.splitlines(keepends=True):
                mh = _HEADING_SESSION_RE.match(line.strip())
                if mh:
                    current_session = mh.group(1).upper()
                pieces = _NON_LINK_PROTECTED_RE.split(line)
                for i in range(0, len(pieces), 2):
                    if not pieces[i]:
                        continue
                    # First inspect/migrate/detach existing Markdown links
                    inspected = _MD_LINK_RE.sub(_rewrite_existing_link, pieces[i])
                    # Then rewrite remaining raw shorthand/legacy citations outside existing links
                    sub_pieces = _PROTECTED_RE.split(inspected)
                    for j in range(0, len(sub_pieces), 2):
                        if sub_pieces[j]:
                            sub_pieces[j] = _rewrite_plain(sub_pieces[j])
                    pieces[i] = "".join(sub_pieces)
                new_lines.append("".join(pieces))

        updated = "".join(new_lines)
        out_file = md_file if in_place else md_file.with_name(f"{md_file.stem}_linked.md")
        out_file.write_text(updated, encoding="utf-8", newline="\n")
        total_links += file_links
        outputs.append(str(out_file))

    for md_file in md_files:
        _rewrite_file(md_file)

    # Pass 2: generate cited-only review HTMLs and prune obsolete ones
    generated_reviews: list[str] = []
    if not detach_audio:
        for s_key in sorted(cited_review_sessions):
            entry = session_idx.get(s_key)
            if entry is None:
                continue
            out_html = _write_review_html(
                entry,
                r_dir,
                cited_only=cited_only_review,
                cited_slide_ids=cited_slides.get(s_key, set()),
                cited_bb_ids=cited_boards.get(s_key, set()),
                bundled_slides=bundled_slides.get(s_key, {}),
                bundled_boards=bundled_boards.get(s_key, {}),
            )
            if out_html is not None:
                generated_reviews.append(entry["name"])

    stale_pruned: list[str] = []
    if (prune_stale_reviews and in_place and md_files and review_dir is None
            and r_dir.is_dir() and r_dir.resolve() == r_dir):
        # Check the actual notes left on disk, including skipped cards, drafts and linked copies.
        keep = {target for _, target in _markdown_targets(base_notes_dir)}
        for html_file in sorted(r_dir.glob("*_review.html")):
            if (re.fullmatch(r"S\d{2,}_review\.html", html_file.name)
                    and html_file.is_file() and not html_file.is_symlink() and html_file not in keep):
                html_file.unlink()
                stale_pruned.append(html_file.name)
        if not any(r_dir.iterdir()):
            r_dir.rmdir()

    return {
        "files_processed": len(md_files),
        "links_injected": total_links,
        "assets_bundled": len(bundled_paths),
        "assets_dir": str(a_dir) if bundled_paths else "",
        "audio_links_detached": audio_links_detached,
        "review_html_generated": sorted(generated_reviews),
        "stale_reviews_pruned": stale_pruned,
        "review_dir": str(r_dir),
        "skipped_missing_targets": skipped_missing,
        "outputs": outputs,
    }
