# AGENTS.md

Repository guide for human and AI contributors working on `hdu-lecture-notes`.

## Layout
- `hdu_capture.py` — Unified CLI (`launch`, `handoff`, `record`, `sheets`, `status`).
- `audio/loopback_recorder.py` — Single-device WASAPI loopback + zero-amplitude keepalive + `ffmpeg` streaming MP3 encoder.
- `browser/cdp_bridge.py` — Zero-dependency stdlib WebSocket CDP bridge, `setSinkId` SPA hook, headless handoff, HDU UI automation, and multi-window helpers.
- `vision/win32_capture.py` — 64-bit safe `PrintWindow(PW_RENDERFULLCONTENT)` capture & window health monitor.
- `vision/slide_dedup.py` — Resolution-invariant Dual-Gate PPT deduplication & red-pen clustering.
- `vision/blackboard.py` — Adaptive chalkboard ROI, OSD clock trim, PTZ pan gate, smart-screen filter, temporal median lecturer erasure, and chalk enhancement.
- `vision/contact_sheet.py` — `3x2` / `2x2` native-tile timestamp contact sheet builder.
- `tests/test_pipeline.py` — 10 unit and end-to-end verification tests (auto-cleans temp artifacts).
- `skill/hdu-lecture-notes/` — Portable Agent Skill specification & player quick-reference.

## Compliance & Privacy Red Lines
- **Never** add CDP `Network.*` calls, intercept network requests, read `<video>.src` / `.currentSrc`, download `.mp4` streams, or bypass auth/CAPTCHA/download restrictions.
- **Never** modify Windows OS audio settings, Volume Mixer, default playback devices, or registry.
- **Never** commit `browser_profile/`, `sessions/`, `recordings/`, `bench_*/`, `tests/_artifacts/`, audio/video files, cookies, tokens, or personal host paths.
- Keep all text files UTF-8 without BOM and LF line endings (enforced via `.gitattributes` and CI).

## Key Engineering Constraints
- **PortAudio concurrency**: Never run two `PyAudioWPatch` `PyAudio()` instances in separate threads of the same Python process (`OSError: -9996 Invalid device`). Always isolate concurrent virtual-sink recorders into separate subprocesses (`--parallel 2`).
- **64-bit Win32 ctypes**: Keep explicit `argtypes`/`restype` on `SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))`, `PrintWindow`, and `gdi32.GetDIBits`.
- **Windows PowerShell 5.1**: Use `;` (not `&&`) when chaining commands in PowerShell 5.1 docs/scripts.

## Verification
```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py --version
.\.venv\Scripts\python.exe -m compileall -q hdu_capture.py audio browser vision tests
.\.venv\Scripts\python.exe -m unittest tests\test_pipeline.py -v
```
In CI (`CI=true`), hardware-dependent Chrome/virtual-sink E2E tests (`test_03`, `test_04`, `test_08`, `test_10`, plus live device/browser checks in `test_06`/`test_07`) are skipped automatically while all core unit tests run.
