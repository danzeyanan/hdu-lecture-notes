# AGENTS.md

Repository guide for human and AI contributors working on `hdu-lecture-notes`.

## When the user wants study notes

Read [the course workflow](skill/hdu-lecture-notes/SKILL.md) first. Use the course and sessions the user requested. Reuse existing notes, homework and recordings before fetching anything. Run the tools yourself and return links to the finished notes. Keep source material unless the user requests cleanup.

The real-course example under Verification is for development tests only.

## Layout
- `hdu_capture.py` — Unified CLI (`launch`, `handoff`, `fetch`, `ingest`, `record`, `pack`, `link-notes`, `clean`, `sheets`, `status`, `audit`, `timeline`, `read-plan`, `check-notes`). Lazy-imports Win32/PyAudio/Chrome so offline commands run on pure stdlib.
- `core/video_ingest.py` — MP4 probing, track selection, slide classification, audio extraction, frame decoding, shared bounded stderr drainer, sheet rebuild helper, nominal 1× timing and resumable downloads.
- `core/mp4_sparse.py` — Remote MP4 index parsing, HTTP byte ranges, AAC extraction, H.264 keyframe decoding and blackboard sampling.
- `core/media_http.py` — Shared cross-origin redirect credential stripping and HTTP opener helpers.
- `core/pack.py` — Upload batch exporter producing PDF/JPG/PNG/overview sheets, <=9.8 MB audio segments, and `INDEX.md`.
- `core/notes_linker.py` — Bundles cited slides/boards into `notes/_assets/`, generates cited-only offline `review.html`, and safely detaches audio links for archiving.
- `core/clean.py` — Pure-stdlib 3-stage media lifecycle cleaner (`staging`, `slim`, `archive`) with dry-run default, Recycle Bin support, and hard safety guards.
- `core/timeline.py` — Segmented dual-time timeline interpolation, union coverage, `current.json`/legacy manifest loader, and XSS-safe offline `review.html` generator.
- `core/audit.py` — Read-only offline course auditor, path traversal guard, incremental cache, and representative slide selector.
- `core/capture_state.py` — Pure-Python `PlaybackProgressTracker`, exclusive sink allocator, unified `evaluate_capture_status`, and atomic `VersionedRunStore`.
- `core/notes_check.py` — Audio `read_plan.json` generator and `check-notes` validator (links, coverage, strong-claim strength, `<details>` spoiler check, fingerprint staleness).
- `audio/loopback_recorder.py` — Single-device WASAPI loopback + zero-amplitude keepalive + `ffmpeg` streaming MP3 encoder with drop tracking, async stderr drain, exit code, and structured `silence_spans`.
- `browser/cdp_bridge.py` — Zero-dependency stdlib WebSocket CDP bridge, fail-closed `setSinkId` SPA hook (pre-installed on `about:blank`), headless handoff, HDU UI automation with verified flags, and multi-window helpers.
- `vision/win32_capture.py` — 64-bit safe `PrintWindow(PW_RENDERFULLCONTENT)` capture & health monitor (static-PPT safe in CDP mode + anomaly recovery).
- `vision/slide_dedup.py` — Dual-Gate PPT deduplication, 1-frame pre-flip ink preservation, OSD clock mask, source classifier, and red-pen clustering.
- `vision/blackboard.py` — Adaptive chalkboard ROI, OSD clock trim, PTZ pan gate, smart-screen filter, cached temporal median lecturer erasure, and chalk enhancement.
- `vision/contact_sheet.py` — `3x2` / `2x2` native-tile timestamp contact sheet builder.
- `tests/test_pipeline.py` and `tests/test_v24_suite.py` — Unit & E2E verification tests (auto-cleans temp artifacts).
- `skill/hdu-lecture-notes/` — Single-source Agent Skill specification, player guide, and notes-generation prompt.

## Course access and local data
- On authorized course pages, use Chrome DevTools or CDP Network to inspect media requests, read `video.currentSrc`, verify HTTP ranges and download MP4 streams as needed. Use the normal sign-in and course verification flow. Keep credentials, cookies and signed URLs out of logs, reports and command lines.
- Work in the project browser profile. Preserve personal profiles, system audio settings, default devices and the Windows registry.
- Keep `browser_profile/`, `sessions/`, `recordings/`, `pilot_*/`, `bench_*/`, `tests/_artifacts/`, classroom media and machine-specific paths out of Git.
- Save text as UTF-8 without BOM. Follow `.gitattributes` for line endings.

## Key Engineering Constraints
- **PortAudio concurrency**. Use one process per virtual-sink recorder. Concurrent `PyAudioWPatch` instances in one process have caused `OSError: -9996` on Windows.
- **64-bit Win32 ctypes**. Keep explicit `argtypes`/`restype` on `SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))`, `PrintWindow`, and `gdi32.GetDIBits`.
- **PowerShell compatibility**. Use separate commands on separate lines in examples intended for Windows PowerShell 5.1.

## Verification
For authorized real-course regression tests, use **光波导原理与器件** by default. Start with **S01**, verify the course and selected session, and use a fresh `pilot_*/` output root separate from `sessions/`. If the lesson is unavailable, report it and keep the offline tests running. Keep CI on local fixtures and mock servers.

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py --version
.\.venv\Scripts\python.exe -m compileall -q hdu_capture.py core audio browser vision tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
Use `CI=true` to skip hardware-dependent end-to-end tests. Report skipped tests separately from passes. For live comparisons, record response-body bytes, elapsed time, peak memory, audio coverage and missed slide changes.
