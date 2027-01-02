"""Pure-stdlib post-processor that links compact note citations to local HD slides, boards & review.html."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from core.audit import _discover_session_names, resolve_audio_path, resolve_session_relpath
from core.timeline import build_timeline, generate_review_html, lecture_to_audio, load_session_manifest

# Protected Markdown regions that must NEVER be rewritten (code fences, display/inline math,
# inline code, existing Markdown links/images, and raw HTML tags).
_PROTECTED_RE = re.compile(
    r"(```[\s\S]*?```|~~~[\s\S]*?~~~|\$\$[\s\S]*?\$\$|\$(?:\\.|[^$\n])+\$|`[^`\n]+`|"
    r"!?\[[^\]]*\]\([^)]+\)|<[^>]+>)"
)
_HEADING_SESSION_RE = re.compile(r"^#{1,6}\s+.*?\b(S\d{2})\b", flags=re.IGNORECASE)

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


def referenced_slide_indices(run_dir: Path) -> set[int]:
    """Read citation numbers only. Never open paths obtained from Markdown."""
    session = run_dir.parent.parent if run_dir.parent.name == "runs" else run_dir
    course = session.parent
    sid = re.escape(session.name)
    # Legacy per-session notes also cite bare filenames and continuous ranges.
    local = {run_dir / "notes.md", session / "notes.md"}
    documents = set(course.glob("*.md")) | local
    if course.parent.name == "sessions":
        notes = course.parent.parent / "notes"
        for base in (notes, notes / "drafts", notes / course.name):
            documents.update(p for p in base.glob("*.md") if base.name == course.name or p.name.startswith(course.name))

    scoped = re.compile(
        rf"(?:\[{sid}(?:\|P|\s+(?:P|#))|(?:^|[/ (]){sid}/(?:runs/[^/\s]+/)?slides/slide_)(\d+)\b",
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


def _ensure_review_html(entry: dict[str, Any], review_dir: Path, generated: set[str]) -> Path | None:
    if entry.get("audio_path") is None:
        return None
    s_name = entry["name"]
    out_html = review_dir / f"{s_name}_review.html"
    if s_name in generated and out_html.is_file():
        return out_html
    review_dir.mkdir(parents=True, exist_ok=True)
    slides_html = [
        {
            "index": sl["index"],
            "t_start": sl["t_start"],
            "t_end": sl["t_end"],
            "rel_path": _rel_posix(sl["raw_path"], review_dir) if sl["raw_path"] else "",
        }
        for sl in entry["slides_for_html"]
    ]
    bb_html = [
        {
            "index": bb["index"],
            "t_start": bb["t_start"],
            "t_end": bb["t_end"],
            "rel_path": _rel_posix(bb["raw_path"], review_dir) if bb["raw_path"] else "",
        }
        for bb in entry["bb_for_html"]
    ]
    generate_review_html(
        session_meta={"course": entry["manifest"].get("course", ""), "session": s_name},
        timeline=entry["timeline"],
        out_path=out_html,
        audio_rel_path=_rel_posix(entry["audio_path"], review_dir),
        slides=slides_html,
        blackboard=bb_html,
    )
    generated.add(s_name)
    return out_html


def _collect_md_files(notes_path: Path) -> list[Path]:
    p = notes_path.resolve()
    if p.is_file():
        return [p]
    if not p.is_dir():
        raise FileNotFoundError(f"Notes path not found: {p}")
    out: list[Path] = []
    for f in sorted(p.rglob("*.md")):
        if "_review" in f.parts or f.stem.endswith("_linked"):
            continue
        out.append(f)
    return out


def link_notes(
    notes_path: Path,
    course_dir: Path,
    *,
    review_dir: Path | None = None,
    in_place: bool = False,
) -> dict[str, Any]:
    """Rewrite safe citation tags in Markdown notes into local HD slide/board and review.html#t= links."""
    n_path = Path(notes_path).resolve()
    c_dir = Path(course_dir).resolve()
    if not c_dir.is_dir():
        raise FileNotFoundError(f"Course directory not found: {c_dir}")

    md_files = _collect_md_files(n_path)
    base_notes_dir = n_path.parent if n_path.is_file() else n_path
    r_dir = Path(review_dir).resolve() if review_dir is not None else (base_notes_dir / "_review" / c_dir.name)
    session_idx = _load_session_index(c_dir)
    generated_reviews: set[str] = set()

    total_links = 0
    skipped_missing = 0
    outputs: list[str] = []

    def _rewrite_file(md_file: Path) -> None:
        nonlocal total_links, skipped_missing
        text = md_file.read_text(encoding="utf-8-sig")
        md_dir = md_file.parent
        current_session: str | None = None
        new_lines: list[str] = []
        file_links = 0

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
                audio_s = _resolve_audio_s(entry, lec_s)
                parts: list[str] = []
                if asset_p is not None:
                    parts.append(f"[{s_key} {kind}{idx_num:02d}]({_rel_posix(asset_p, md_dir)})")
                    file_links += 1
                else:
                    skipped_missing += 1
                    parts.append(f"{s_key} {kind}{idx_num:02d}")
                if audio_s is not None:
                    rev_p = _ensure_review_html(entry, r_dir, generated_reviews)
                    if rev_p is not None:
                        parts.append(f"[▶{ts}]({_rel_posix(rev_p, md_dir)}#t={audio_s:.2f})")
                        file_links += 1
                else:
                    skipped_missing += 1
                    parts.append(ts)
                if asset_p is None and audio_s is None:
                    return m.group(0)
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
                file_links += 1
                return f"[{s_key} {kind}{idx_num:02d}]({_rel_posix(asset_p, md_dir)})"

            def _repl_time(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                ts = m.group("ts")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                audio_s = _resolve_audio_s(entry, _parse_ts_sec(ts))
                if audio_s is None:
                    skipped_missing += 1
                    return m.group(0)
                rev_p = _ensure_review_html(entry, r_dir, generated_reviews)
                if rev_p is None:
                    skipped_missing += 1
                    return m.group(0)
                file_links += 1
                return f"[{s_key} ▶{ts}]({_rel_posix(rev_p, md_dir)}#t={audio_s:.2f})"

            def _repl_legacy_time(m: re.Match[str]) -> str:
                nonlocal file_links, skipped_missing
                s_key = m.group("s").upper()
                ts = m.group("ts")
                entry = session_idx.get(s_key)
                if entry is None:
                    skipped_missing += 1
                    return m.group(0)
                audio_s = _resolve_audio_s(entry, _parse_ts_sec(ts))
                if audio_s is None:
                    skipped_missing += 1
                    return m.group(0)
                rev_p = _ensure_review_html(entry, r_dir, generated_reviews)
                if rev_p is None:
                    skipped_missing += 1
                    return m.group(0)
                file_links += 1
                return f"[{m.group(0)[1:-1]}]({_rel_posix(rev_p, md_dir)}#t={audio_s:.2f})"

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
                file_links += 1
                return f"[{m.group(0)[1:-1]}]({_rel_posix(sp, md_dir)})"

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

                def _sc_ppt(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    sp = entry["slides"].get(int(m.group("idx")))
                    if sp is None:
                        skipped_missing += 1
                        return m.group(0)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(sp, md_dir)})"

                def _sc_bb(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    bp = entry["blackboard"].get(int(m.group("idx")))
                    if bp is None:
                        skipped_missing += 1
                        return m.group(0)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(bp, md_dir)})"

                def _sc_slide_us(m: re.Match[str]) -> str:
                    nonlocal file_links, skipped_missing
                    sp = entry["slides"].get(int(m.group("idx")))
                    if sp is None:
                        skipped_missing += 1
                        return m.group(0)
                    file_links += 1
                    return f"[{m.group(0)}]({_rel_posix(sp, md_dir)})"

                # Re-split so links injected by earlier rules are never double-wrapped.
                sub_parts = _PROTECTED_RE.split(chunk)
                for i in range(0, len(sub_parts), 2):
                    if sub_parts[i]:
                        s = _SCOPED_PPT_RE.sub(_sc_ppt, sub_parts[i])
                        s = _SCOPED_BB_RE.sub(_sc_bb, s)
                        s = _SCOPED_SLIDE_US_RE.sub(_sc_slide_us, s)
                        sub_parts[i] = s
                return "".join(sub_parts)

            # Apply rules in strict order, shielding already-created Markdown links after each pass.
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

        # Split whole file on fenced code blocks first so headings inside code never change session scope.
        fence_re = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)")
        for chunk_idx, chunk in enumerate(fence_re.split(text)):
            if chunk_idx % 2 == 1:
                new_lines.append(chunk)
                continue
            for line in chunk.splitlines(keepends=True):
                mh = _HEADING_SESSION_RE.match(line.strip())
                if mh:
                    current_session = mh.group(1).upper()
                pieces = _PROTECTED_RE.split(line)
                for i in range(0, len(pieces), 2):
                    if pieces[i]:
                        pieces[i] = _rewrite_plain(pieces[i])
                new_lines.append("".join(pieces))

        updated = "".join(new_lines)
        out_file = md_file if in_place else md_file.with_name(f"{md_file.stem}_linked.md")
        out_file.write_text(updated, encoding="utf-8")
        total_links += file_links
        outputs.append(str(out_file))

    for md_file in md_files:
        _rewrite_file(md_file)

    return {
        "files_processed": len(md_files),
        "links_injected": total_links,
        "review_html_generated": sorted(generated_reviews),
        "review_dir": str(r_dir),
        "skipped_missing_targets": skipped_missing,
        "outputs": outputs,
    }
