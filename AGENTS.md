# AGENTS.md

Repository guide for human and AI contributors working on `hdu-lecture-notes`.

## Layout
- `hdu_capture.py` — Unified CLI (`launch`, `handoff`, `record`, `sheets`, `status`, `audit`, `timeline`, `read-plan`, `check-notes`). Lazy-imports Win32/PyAudio/Chrome so offline commands run on pure stdlib.
- `core/timeline.py` — Segmented dual-time timeline interpolation, union coverage, `current.json`/legacy manifest loader, and XSS-safe offline `review.html` generator.
- `core/audit.py` — Read-only offline course auditor, path traversal guard, incremental cache, and representative slide selector.
- `core/capture_state.py` — Pure-Python `PlaybackProgressTracker`, exclusive sink allocator, unified `evaluate_capture_status`, and atomic `VersionedRunStore`.
- `core/notes_check.py` — Audio `read_plan.json` generator and `check-notes` validator (links, coverage, strong-claim strength, `<details>` spoiler check, fingerprint staleness).
- `audio/loopback_recorder.py` — Single-device WASAPI loopback + zero-amplitude keepalive + `ffmpeg` streaming MP3 encoder with drop tracking, async stderr drain, exit code, and structured `silence_spans`.
- `browser/cdp_bridge.py` — Zero-dependency stdlib WebSocket CDP bridge, fail-closed `setSinkId` SPA hook (pre-installed on `about:blank`), headless handoff, HDU UI automation with verified flags, and multi-window helpers.
- `vision/win32_capture.py` — 64-bit safe `PrintWindow(PW_RENDERFULLCONTENT)` capture & health monitor (static-PPT safe in CDP mode + anomaly recovery).
- `vision/slide_dedup.py` — Dual-Gate PPT deduplication, 1-frame pre-flip ink preservation, OSD clock mask, source classifier, and red-pen clustering.
- `vision/blackboard.py` — Adaptive chalkboard ROI, OSD clock trim, PTZ pan gate, smart-screen/whiteboard helpers, cached temporal median lecturer erasure, and chalk enhancement.
- `vision/contact_sheet.py` — `3x2` / `2x2` native-tile timestamp contact sheet builder.
- `tests/test_pipeline.py` & `tests/test_v24_suite.py` — 21 unit & E2E verification tests (auto-cleans temp artifacts).
- `skill/hdu-lecture-notes/` — Single-source Agent Skill specification, player guide, and notes-generation prompt.

## Compliance & Privacy Red Lines
- **Never** add CDP `Network.*` calls, intercept network requests, read `<video>.src` / `.currentSrc`, download `.mp4` streams, or bypass auth/CAPTCHA/download restrictions.
- **Never** modify Windows OS audio settings, Volume Mixer, default playback devices, or registry.
- **Never** commit `browser_profile/`, `sessions/`, `recordings/`, `pilot_*/`, `bench_*/`, `tests/_artifacts/`, audio/video files, cookies, tokens, or personal host paths.
- Keep all text files UTF-8 without BOM and LF line endings (enforced via `.gitattributes` and CI).

## Key Engineering Constraints
- **PortAudio concurrency**: Never run two `PyAudioWPatch` `PyAudio()` instances in separate threads of the same Python process (`OSError: -9996 Invalid device`). Always isolate concurrent virtual-sink recorders into separate subprocesses (`--parallel 2` / `3`).
- **64-bit Win32 ctypes**: Keep explicit `argtypes`/`restype` on `SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))`, `PrintWindow`, and `gdi32.GetDIBits`.
- **Windows PowerShell 5.1**: Use `;` (not `&&`) when chaining commands in PowerShell 5.1 docs/scripts.

## Verification
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py --version
.\.venv\Scripts\python.exe -m compileall -q hdu_capture.py core audio browser vision tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
In CI (`CI=true`), hardware-dependent Chrome/virtual-sink E2E tests are skipped automatically while all core unit tests (`15/21`) run and pass.
