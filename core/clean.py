"""Pure-stdlib media lifecycle & Recycle Bin cleanup engine (`clean`).

Stages:
  staging  Recycle upload staging folders (`exports/<course>/`, legacy `gemini_upload/<course>/`).
  slim     Recycle staging, unlinked sheets, redundant raw boards, failed runs and test clips.
           Only --prune-uncited may remove unannotated, uncited active slides.
  archive  Post-exam archive: entire `sessions/<course>/` + staging + `audit/<course>/`
           + unreferenced `notes/_review/<course>/`.
           HARD-BLOCKED (even with --force) if any `*.md` note still lives inside `sessions/<course>/`.

Safety guarantees:
  - Pure stdlib (zero PIL/NumPy/PyAudio/Chrome/FFmpeg imports).
  - Never edits any `.md` file or `manifest.json`.
  - Default is dry-run; deletion requires explicit `--apply`.
  - Default deletion backend on Windows is Recycle Bin via 64-bit safe `SHFileOperationW` (`FOF_ALLOWUNDO`).
  - Hard denylist rejects `browser_profile*`, `.git`, `.venv`, code dirs, `notes/*.md`, `notes/_assets/`,
    symlinks/junctions, UNC/extended paths, and anything escaping the workspace/allowed root.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.audit import _discover_session_names
from core.notes_check import check_notes
from core.notes_linker import _parse_asset_target, _strip_non_link_protected, referenced_assets_for_course

VALID_STAGES = frozenset({"staging", "slim", "archive"})
_HARD_DENY_TOP_NAMES = frozenset(
    {
        "browser_profile",
        ".git",
        ".venv",
        "core",
        "vision",
        "audio",
        "browser",
        "skill",
        "tests",
        "docs",
        "hdu_capture.py",
        "pyproject.toml",
        "readme.md",
        "changelog.md",
        "agents.md",
    }
)
_SLIDE_FILE_RE = re.compile(r"^slide_(\d+)\.png$", flags=re.IGNORECASE)
_BB_ENH_FILE_RE = re.compile(r"^bb_(\d+)_enhanced\.png$", flags=re.IGNORECASE)
_BB_RAW_FILE_RE = re.compile(r"^bb_(\d+)_raw\.png$", flags=re.IGNORECASE)
_TEST_CLIP_DIR_RE = re.compile(r"^S\d+.*test", flags=re.IGNORECASE)
_STRAY_TMP_RE = re.compile(r"^\.tmp_", flags=re.IGNORECASE)

# Win32 SHFileOperationW constants
_FO_DELETE = 0x0003
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400
_RECYCLE_FLAGS = _FOF_SILENT | _FOF_NOCONFIRMATION | _FOF_ALLOWUNDO | _FOF_NOERRORUI


def _build_shfileopstruct_cls() -> type[ctypes.Structure]:
    """Build exact ABI-matching SHFILEOPSTRUCTW for 64-bit (56 B) or 32-bit (30 B) Windows."""
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        class _SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", ctypes.c_void_p),
                ("pTo", ctypes.c_void_p),
                ("fFlags", wintypes.WORD),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", ctypes.c_void_p),
            ]
        return _SHFILEOPSTRUCTW

    class _SHFILEOPSTRUCTW32(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_void_p),
            ("pTo", ctypes.c_void_p),
            ("fFlags", wintypes.WORD),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_void_p),
        ]
    return _SHFILEOPSTRUCTW32


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink() or os.path.islink(str(path)):
        return True
    try:
        st = os.lstat(str(path))
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT (junctions / symlinks)
            return True
    except OSError:
        return False
    return False


def _is_hard_protected(path: Path, allowed_roots: list[Path], workspace_root: Path) -> str | None:
    """Return a non-empty reason string if `path` must NEVER be deleted (even under --force)."""
    if _is_symlink_or_reparse(path):
        return "symlink_or_junction"
    try:
        resolved = path.resolve()
    except OSError:
        return "unresolvable_path"

    if resolved != Path(os.path.abspath(path)):
        return "redirected_path"
    if not any(resolved.is_relative_to(r.resolve()) for r in allowed_roots):
        return "outside_allowed_root"

    ws = workspace_root.resolve()
    if resolved == ws:
        return "workspace_root"

    if resolved.is_relative_to(ws):
        rel_parts = resolved.relative_to(ws).parts
        if rel_parts:
            top = rel_parts[0].casefold()
            if top in _HARD_DENY_TOP_NAMES or top.startswith("browser_profile"):
                return f"protected_top_level:{top}"
            if top == "notes":
                if len(rel_parts) >= 2 and rel_parts[1].casefold() == "_assets":
                    return "protected_notes_assets"
                if resolved.suffix.lower() == ".md":
                    return "protected_notes_markdown"
                if len(rel_parts) >= 2 and rel_parts[1].casefold() == "drafts":
                    return "protected_notes_drafts"
            if top == "sessions" and resolved.is_file() and resolved.suffix.lower() == ".md":
                return "protected_in_session_markdown"
    if resolved.is_dir():
        staging = resolved.parent in (ws / "exports", ws / "gemini_upload")
        for md in resolved.rglob("*.md"):
            if staging and md.parent == resolved and md.name in {"INDEX.md", "GEMINI_PROMPTS.md"}:
                continue
            return "protected_dir_contains_markdown"

    # Never delete Markdown files anywhere inside allowed roots when targeted individually
    if resolved.is_file() and resolved.suffix.lower() == ".md":
        return "protected_markdown_file"
    return None


def _dir_stats(path: Path) -> tuple[int, int]:
    """Return `(file_count, total_bytes)` for a file or directory without following symlinks."""
    if path.is_file() and not _is_symlink_or_reparse(path):
        try:
            return 1, int(path.stat().st_size)
        except OSError:
            return 0, 0
    if not path.is_dir() or _is_symlink_or_reparse(path):
        return 0, 0
    n_files = 0
    n_bytes = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not _is_symlink_or_reparse(Path(root) / d)]
        for fn in files:
            fp = Path(root) / fn
            if _is_symlink_or_reparse(fp):
                continue
            try:
                n_files += 1
                n_bytes += int(fp.stat().st_size)
            except OSError:
                pass
    return n_files, n_bytes


def _reject_network_path(path: Path) -> None:
    # Reject these syntactically. Even lstat() on a UNC path may try to contact a server.
    if str(path).replace("/", "\\").startswith("\\\\"):
        raise ValueError("Refusing UNC or extended cleanup path.")


def _validate_recycle_paths(paths: list[Path]) -> list[str]:
    """Normalize and validate paths for safe `SHFileOperationW(FOF_ALLOWUNDO)` deletion."""
    normalized: list[str] = []
    for p in paths:
        _reject_network_path(p)
        if _is_symlink_or_reparse(p):
            raise ValueError(f"Refusing to recycle symlink/junction: {p}")
        abs_s = os.path.abspath(str(p.resolve())).replace("/", "\\").rstrip("\\")
        if abs_s.startswith("\\\\?\\") or abs_s.startswith("\\\\"):
            raise ValueError(f"Refusing UNC or extended path for Recycle Bin: {abs_s}")
        if len(abs_s) >= 259:
            raise ValueError(f"Path exceeds Windows MAX_PATH (259) for Recycle Bin: {abs_s}")
        if not abs_s or (len(abs_s) <= 3 and abs_s.endswith(":")):
            raise ValueError(f"Refusing root drive path: {abs_s}")
        normalized.append(abs_s)
    return normalized


def _chunk_paths_for_shellop(abs_paths: list[str], *, max_items: int = 100, max_chars: int = 16000) -> list[list[str]]:
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for s in abs_paths:
        extra = len(s) + 1
        if cur and (len(cur) >= max_items or cur_len + extra > max_chars):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(s)
        cur_len += extra
    if cur:
        chunks.append(cur)
    return chunks


def recycle_paths(
    paths: list[Path],
    *,
    allowed_roots: list[Path],
    workspace_root: Path,
    permanent: bool = False,
) -> dict[str, Any]:
    """Move paths to Windows Recycle Bin (default) or delete permanently (`permanent=True`)."""
    existing: list[Path] = []
    for raw_p in paths:
        p = Path(raw_p)
        _reject_network_path(p)
        if not p.exists() and not _is_symlink_or_reparse(p):
            continue
        reason = _is_hard_protected(p, allowed_roots, workspace_root)
        if reason is not None:
            raise ValueError(f"Hard-protected path refused ({reason}): {p}")
        existing.append(p)

    if not existing:
        return {"backend": "permanent" if permanent else "recycle_bin", "deleted_count": 0, "batches": 0}

    if permanent:
        for p in existing:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        return {"backend": "permanent", "deleted_count": len(existing), "batches": 1}

    if sys.platform != "win32":
        raise RuntimeError("Recycle Bin requires Windows; pass --permanent on non-Windows.")

    abs_paths = _validate_recycle_paths(existing)
    struct_cls = _build_shfileopstruct_cls()
    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(struct_cls)]
    shell32.SHFileOperationW.restype = ctypes.c_int

    chunks = _chunk_paths_for_shellop(abs_paths)
    for batch in chunks:
        # create_unicode_buffer appends one trailing NUL, so joining with "\0" + "\0" yields double-NUL.
        buf = ctypes.create_unicode_buffer("\0".join(batch) + "\0")
        op = struct_cls()
        op.hwnd = None
        op.wFunc = _FO_DELETE
        op.pFrom = ctypes.addressof(buf)
        op.pTo = None
        op.fFlags = _RECYCLE_FLAGS
        op.fAnyOperationsAborted = 0
        op.hNameMappings = None
        op.lpszProgressTitle = None
        rc = int(shell32.SHFileOperationW(ctypes.byref(op)))
        if rc != 0 or int(op.fAnyOperationsAborted) != 0:
            raise RuntimeError(
                f"SHFileOperationW failed (rc={rc}, aborted={op.fAnyOperationsAborted}) "
                f"for batch starting with {batch[0]}"
            )
    return {"backend": "recycle_bin", "deleted_count": len(existing), "batches": len(chunks)}


def _inspect_active_run(session_dir: Path) -> tuple[Path | None, str | None, str | None]:
    """Return `(active_run_dir, active_run_id, error_code)` and fail closed if `current.json` is damaged."""
    ptr = session_dir / "current.json"
    if ptr.is_file():
        try:
            data = json.loads(ptr.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None, None, "current.json_corrupted"
        if not isinstance(data, dict):
            return None, None, "current.json_corrupted"
        rel = str(data.get("manifest_path") or "").replace("\\", "/")
        run_id = str(data.get("run_id") or "") or None
        if not rel:
            return None, None, "current.json_missing_manifest_path"
        m_path = (session_dir / rel).resolve()
        if not m_path.is_relative_to(session_dir.resolve()) or not m_path.is_file():
            return None, None, "current.json_target_missing"
        if m_path != session_dir / "manifest.json" and (
            m_path.name != "manifest.json" or m_path.parent.parent != session_dir / "runs"
            or (run_id and m_path.parent.name != run_id)
        ):
            return None, None, "current.json_inconsistent_manifest_path"
        return m_path.parent, run_id, None
    if (session_dir / "manifest.json").is_file():
        return session_dir.resolve(), "legacy", None
    runs_dir = session_dir / "runs"
    if runs_dir.is_dir() and any(d.is_dir() for d in runs_dir.iterdir()):
        return None, None, "runs_without_current_json"
    return None, None, None


def _is_healthy_or_protected_run(
    run_dir: Path,
    s_key: str,
    referenced_run_ids: dict[str, set[str]],
) -> bool:
    """Keep clip runs, note-referenced runs, runs containing Markdown, and valid complete/review runs."""
    if run_dir.name in referenced_run_ids.get(s_key, set()):
        return True
    if any(p.is_file() and not _is_symlink_or_reparse(p) for p in run_dir.rglob("*.md")):
        return True
    m_path = run_dir / "manifest.json"
    if not m_path.is_file():
        # A capture in progress has no manifest yet. Only discard a recorded failed attempt.
        return not (run_dir / "attempt.json").is_file() or (run_dir / "audio.mp3").is_file()
    try:
        data = json.loads(m_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return True
    return (
        not isinstance(data, dict)
        or data.get("stop_reason") == "time_range_clip"
        or data.get("capture_status") not in ("failed", "partial")
        or (run_dir / "audio.mp3").is_file()
    )


def _prunable_slide_indices(active_dir: Path) -> set[int]:
    """Only explicitly listed, unannotated slides can be pruned."""
    data = json.loads((active_dir / "manifest.json").read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("slides"), list):
        raise ValueError("invalid slides list")
    known: set[int] = set()
    annotated: set[int] = set()
    for slide in data["slides"]:
        idx = int(slide["index"])
        known.add(idx)
        if slide.get("has_annotations"):
            annotated.add(idx)
    return known - annotated


def _review_htmls_reference_uncited(
    review_dir: Path,
    course_name: str,
    cited_slides: dict[str, set[int]],
    cited_boards: dict[str, set[int]],
    course_dir: Path,
) -> list[str]:
    """Detect `_review/<course>/*.html` files that still link to uncited session PNGs."""
    if not review_dir.is_dir():
        return []
    href_re = re.compile(r'href="([^"]+)"', flags=re.IGNORECASE)
    c_res = course_dir.resolve()
    bad_htmls: list[str] = []
    for hf in sorted(review_dir.glob("*_review.html")):
        if not hf.is_file():
            continue
        text = hf.read_text(encoding="utf-8-sig")
        found_uncited = False
        for m in href_re.finditer(text):
            raw = unquote(m.group(1).split("#", 1)[0]).replace("\\", "/").strip()
            if not raw or raw.startswith(("http://", "https://", "mailto:")):
                continue
            parsed = _parse_asset_target(raw, course_name)
            if parsed is None or "_assets/" in raw:
                continue
            tgt_abs = (hf.parent / raw).resolve()
            if not tgt_abs.is_relative_to(c_res):
                continue
            s_key, kind, idx_num = parsed
            cited_set = (cited_slides if kind == "P" else cited_boards).get(s_key, set())
            if idx_num not in cited_set:
                found_uncited = True
                break
        if found_uncited:
            bad_htmls.append(hf.name)
    return bad_htmls


def _is_test_clip_referenced(clip_name: str, course_dir: Path, notes_dir: Path) -> bool:
    """Return True if any `.md` note in `course_dir` or `notes_dir` mentions `clip_name`."""
    candidates: list[Path] = []
    if course_dir.is_dir():
        candidates.extend(p for p in course_dir.glob("*.md") if p.is_file())
    if notes_dir.is_dir():
        c_name = course_dir.name
        for base in (notes_dir, notes_dir / "drafts", notes_dir / c_name):
            if base.is_dir():
                candidates.extend(
                    p for p in base.glob("*.md") if p.is_file() and (base.name == c_name or p.name.startswith(c_name))
                )
    for md_p in candidates:
        try:
            text = _strip_non_link_protected(md_p.read_text(encoding="utf-8-sig"))
        except OSError:
            continue
        if clip_name in text:
            return True
    return False


def _add_target(
    category: str,
    path: Path,
    targets: list[Path],
    seen: set[Path],
    by_cat: dict[str, dict[str, int]],
) -> None:
    try:
        key = path.resolve()
    except OSError:
        key = path
    if key in seen:
        return
    if not path.exists() and not _is_symlink_or_reparse(path):
        return
    seen.add(key)
    nf, nb = _dir_stats(path)
    if nf == 0 and not path.is_dir():
        return
    targets.append(path)
    slot = by_cat.setdefault(category, {"entries": 0, "files": 0, "bytes": 0})
    slot["entries"] += 1
    slot["files"] += nf
    slot["bytes"] += nb


def clean_course(
    *,
    course_name: str = "",
    course_dir: Path | None = None,
    stage: str = "slim",
    workspace_root: Path | None = None,
    notes_dir: Path | None = None,
    apply: bool = False,
    permanent: bool = False,
    force: bool = False,
    prune_uncited: bool = False,
) -> dict[str, Any]:
    """Plan (dry-run default) or execute safe Recycle Bin cleanup for one course."""
    st = str(stage or "slim").strip().lower()
    if st not in VALID_STAGES:
        raise ValueError(f"Unsupported clean stage {stage!r}; expected one of {sorted(VALID_STAGES)}")

    for supplied in (workspace_root, course_dir, notes_dir):
        if supplied is not None:
            _reject_network_path(Path(supplied))
    default_ws = Path(__file__).resolve().parent.parent
    ws_root = Path(workspace_root).resolve() if workspace_root is not None else default_ws
    c_name = course_name.strip() or (Path(course_dir).name if course_dir is not None else "")
    if not c_name or c_name in {".", ".."} or any(ch in c_name for ch in "/\\:"):
        raise ValueError("Expected a single course name, not a path.")
    source = Path(course_dir) if course_dir is not None else ws_root / "sessions" / c_name
    c_dir = source.resolve()
    if c_dir != Path(os.path.abspath(source)) or c_dir.name != c_name:
        raise ValueError("Course path is redirected or inconsistent with the course name.")
    n_dir = Path(notes_dir).resolve() if notes_dir is not None else (ws_root / "notes").resolve()
    if ws_root.is_relative_to(c_dir) or n_dir.is_relative_to(c_dir) or c_dir.is_relative_to(n_dir):
        raise ValueError("Course must be separate from the workspace root and notes.")
    if c_dir.parent != ws_root / "sessions" and st == "archive" and not any(
        d.is_dir() and re.fullmatch(r"S\d{2,}", d.name) for d in c_dir.glob("S*")
    ):
        raise ValueError("Refusing to archive a custom directory without any session folders.")
    staging_dirs = (ws_root / "exports" / c_name, ws_root / "exports" / f"pack_{c_name}", ws_root / "gemini_upload" / c_name)
    review_dir = n_dir / "_review" / c_name
    audit_dir = ws_root / "audit" / c_name
    allowed_roots = [c_dir, review_dir, audit_dir, *staging_dirs]

    block_reasons: list[str] = []
    targets: list[Path] = []
    refs = referenced_assets_for_course(n_dir, c_dir)
    # Exclude exact links AND their enclosing directories, including a link buried in a sheet or old run.
    seen_targets = {p for target in refs["linked_paths"] for p in (target, *target.parents)}
    by_cat: dict[str, dict[str, int]] = {}
    protected_kept = 0

    def _collect_staging() -> None:
        for cand in staging_dirs:
            if cand.exists():
                _add_target("staging", cand, targets, seen_targets, by_cat)

    def _check_course_notes_ok() -> list[str]:
        if not refs["final_notes_dir_files"]:
            return []
        res = check_notes(
            n_dir, source_root=c_dir, profile="personal",
            selected_files=[Path(p) for p in refs["final_notes_dir_files"]],
        )
        broken = res["stats"]["broken_links"]
        return [f"《{c_name}》成品笔记存在 {broken} 条断链"] if broken else []

    if st == "staging":
        _collect_staging()
    else:
        cited_slides: dict[str, set[int]] = refs["slides"]
        cited_boards: dict[str, set[int]] = refs["blackboard"]

        if st == "slim":
            if prune_uncited and not force:
                if refs["note_files_found"] == 0:
                    block_reasons.append(f"未找到《{c_name}》的任何笔记文件，拒绝清理未引用课件（可加 --force 覆盖）。")
                if c_dir.is_dir():
                    stale_rev = _review_htmls_reference_uncited(review_dir, c_name, cited_slides, cited_boards, c_dir)
                    if stale_rev:
                        block_reasons.append(
                            f"notes/_review/{c_name}/ 中仍有 {len(stale_rev)} 个 HTML 指向未引用原图"
                            f"（如 {', '.join(stale_rev[:4])}）；请先运行："
                            f'hdu_capture.py link-notes --course "{c_name}" --in-place --bundle-assets --check'
                        )
                broken_msgs = _check_course_notes_ok()
                block_reasons.extend(broken_msgs)

            _collect_staging()
            if c_dir.is_dir():
                for s_name in _discover_session_names(c_dir):
                    s_dir = c_dir / s_name
                    if not s_dir.is_dir():
                        continue  # Queue metadata may include sessions that were never captured.
                    if _is_symlink_or_reparse(s_dir):
                        block_reasons.append(f"[硬保护] {s_name} 是链接目录，跳过清理。")
                        continue
                    s_key = s_name.upper()
                    active_dir, active_run_id, active_err = _inspect_active_run(s_dir)

                    if active_err is not None:
                        block_reasons.append(
                            f"[硬保护] {s_name}: 无法安全定位活跃版本（{active_err}），拒绝清理其 runs/ 目录。"
                        )
                        continue

                    # Stray .tmp_* files directly in session dir
                    for child in sorted(s_dir.iterdir()):
                        if child.is_file() and _STRAY_TMP_RE.match(child.name):
                            _add_target("stale_tmp", child, targets, seen_targets, by_cat)

                    # Unreferenced stale runs/ (keep active, clips, note-referenced, .md-bearing & healthy runs!)
                    runs_dir = s_dir / "runs"
                    if runs_dir.is_dir():
                        for r_child in sorted(runs_dir.iterdir()):
                            if not r_child.is_dir() or _is_symlink_or_reparse(r_child):
                                continue
                            is_active = (active_dir is not None and r_child.resolve() == active_dir.resolve()) or (
                                active_run_id is not None and r_child.name == active_run_id
                            )
                            if is_active:
                                for tmp_f in sorted(r_child.iterdir()):
                                    if tmp_f.is_file() and _STRAY_TMP_RE.match(tmp_f.name):
                                        _add_target("stale_tmp", tmp_f, targets, seen_targets, by_cat)
                                continue
                            if _is_healthy_or_protected_run(r_child, s_key, refs["referenced_run_ids"]):
                                protected_kept += _dir_stats(r_child)[0]
                                continue
                            _add_target("stale_runs", r_child, targets, seen_targets, by_cat)

                    if active_dir is None or not active_dir.is_dir():
                        continue

                    # Keep audio, manifest, attempt
                    for keep_f in ("audio.mp3", "manifest.json", "attempt.json"):
                        if (active_dir / keep_f).is_file():
                            protected_kept += 1

                    # sheets/ and sheets_clean/ (skip empty 0-file directories from --no-sheets)
                    for sh_name in ("sheets", "sheets_clean"):
                        sh_dir = active_dir / sh_name
                        if sh_dir.is_dir() and _dir_stats(sh_dir)[0] > 0:
                            _add_target("sheets", sh_dir, targets, seen_targets, by_cat)

                    # Slides: default keeps ALL slides; --prune-uncited drops only uncited non-annotated slides.
                    sl_dir = active_dir / "slides"
                    cited_s = cited_slides.get(s_key, set())
                    prune_ids: set[int] = set()
                    if prune_uncited:
                        try:
                            prune_ids = _prunable_slide_indices(active_dir) - cited_s
                        except (OSError, ValueError, KeyError, TypeError):
                            block_reasons.append(f"[硬保护] {s_name} 的 manifest.json 损坏，无法核对批注页。")
                            continue
                    if sl_dir.is_dir():
                        for fp in sorted(sl_dir.iterdir()):
                            if not fp.is_file() or _is_symlink_or_reparse(fp):
                                continue
                            ms = _SLIDE_FILE_RE.match(fp.name)
                            if not ms:
                                continue
                            if int(ms.group(1)) not in prune_ids:
                                protected_kept += 1
                            else:
                                _add_target("slides_uncited", fp, targets, seen_targets, by_cat)

                    # A raw board without a usable enhanced counterpart is the only surviving copy.
                    bb_dir = active_dir / "blackboard"
                    if bb_dir.is_dir():
                        for fp in sorted(bb_dir.iterdir()):
                            if not fp.is_file() or _is_symlink_or_reparse(fp):
                                continue
                            mr = _BB_RAW_FILE_RE.match(fp.name)
                            if mr:
                                enhanced = bb_dir / f"bb_{mr.group(1)}_enhanced.png"
                                if not enhanced.is_file() or _is_symlink_or_reparse(enhanced) or not enhanced.stat().st_size:
                                    protected_kept += 1
                                else:
                                    _add_target("blackboard_raw", fp, targets, seen_targets, by_cat)
                                continue
                            if _BB_ENH_FILE_RE.match(fp.name):
                                protected_kept += 1

                # Throwaway test clip directories directly under course_dir (never if containing *.md!)
                for child in sorted(c_dir.iterdir()):
                    if child.is_dir() and _TEST_CLIP_DIR_RE.match(child.name):
                        if (
                            not _is_test_clip_referenced(child.name, c_dir, n_dir)
                            and not any(p.is_file() and not _is_symlink_or_reparse(p) for p in child.rglob("*.md"))
                        ):
                            _add_target("test_clips", child, targets, seen_targets, by_cat)

        elif st == "archive":
            # UNBYPASSABLE HARD GUARD (even with --force!): never archive sessions/<course> holding *.md notes!
            if refs["in_course_md_files"]:
                sample = ", ".join(Path(p).name for p in refs["in_course_md_files"][:4])
                block_reasons.append(
                    f"[硬保护] sessions/{c_name}/ 内仍包含 {len(refs['in_course_md_files'])} 份 Markdown 笔记"
                    f"（如 {sample}）；请先将笔记及所需原图迁移至 notes/，即使 --force 也拒绝整删。"
                )

            if refs["session_link_files"]:
                sample = ", ".join(Path(p).name for p in refs["session_link_files"][:3])
                block_reasons.append(
                    f"[硬保护] {len(refs['session_link_files'])} 份笔记仍链接 sessions/{c_name}/（如 {sample}）。"
                )
            if refs["review_sessions"]:
                block_reasons.append(
                    f"[硬保护] 笔记仍引用 _review/{c_name}/ 回听页（{len(refs['review_sessions'])} 节）。"
                )
            if not force:
                if not refs["final_notes_dir_files"]:
                    if refs["notes_dir_files"]:
                        sample_d = ", ".join(Path(p).name for p in refs["notes_dir_files"][:3])
                        block_reasons.append(
                            f"notes/ 中仅有分批底稿（如 {sample_d}），尚无整科成品讲义，拒绝考后归档。"
                        )
                    else:
                        block_reasons.append(f"notes/ 中未找到《{c_name}》的成品讲义，拒绝考后归档。")
                if refs["unresolved_asset_tags"]:
                    sample_u = ", ".join(refs["unresolved_asset_tags"][:3])
                    block_reasons.append(
                        f"成品讲义仍含 {len(refs['unresolved_asset_tags'])} 处未解析的图片引用（如 {sample_u}），拒绝考后归档。"
                    )
                broken_msgs = _check_course_notes_ok()
                block_reasons.extend(broken_msgs)

            if not block_reasons:
                _collect_staging()
                if c_dir.is_dir():
                    _add_target("sessions_archive", c_dir, targets, seen_targets, by_cat)
                if audit_dir.is_dir() and not any(audit_dir.rglob("*.md")):
                    _add_target("audit_cache", audit_dir, targets, seen_targets, by_cat)
                if review_dir.is_dir() and all(
                    f.is_file() and re.fullmatch(r"S\d{2,}_review\.html", f.name) for f in review_dir.iterdir()
                ):
                    _add_target("review_html", review_dir, targets, seen_targets, by_cat)

    # Final hard-denylist sanity check over every proposed target
    for tp in targets:
        reason = _is_hard_protected(tp, allowed_roots, ws_root)
        if reason is not None:
            block_reasons.append(f"[硬保护] 命中保护路径 ({reason})：{tp}")

    blocked = len(block_reasons) > 0
    total_files = sum(v["files"] for v in by_cat.values())
    total_bytes = sum(v["bytes"] for v in by_cat.values())
    summary_by_cat = {
        k: {
            "entries": v["entries"],
            "files": v["files"],
            "mib": round(v["bytes"] / (1024.0 * 1024.0), 2),
        }
        for k, v in by_cat.items()
    }

    mode = "dry_run"
    backend = "permanent" if permanent else "recycle_bin"
    exec_info: dict[str, Any] = {}
    if apply and not blocked and targets:
        exec_info = recycle_paths(
            targets,
            allowed_roots=allowed_roots,
            workspace_root=ws_root,
            permanent=permanent,
        )
        mode = "applied"
    elif apply and not blocked and not targets:
        mode = "applied"
        exec_info = {"backend": backend, "deleted_count": 0, "batches": 0}

    return {
        "stage": st,
        "course": c_name,
        "course_dir": str(c_dir),
        "mode": mode,
        "backend": backend,
        "blocked": blocked,
        "block_reasons": block_reasons,
        "summary_by_category": summary_by_cat,
        "total_entries": len(targets),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_mib": round(total_bytes / (1024.0 * 1024.0), 2),
        "protected_files_kept": protected_kept,
        "targets": [str(p) for p in targets],
        "execution": exec_info,
    }
