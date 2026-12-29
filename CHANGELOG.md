# Changelog

All notable changes to `hdu-lecture-notes` are documented in this file.

## [2.3.0] - 2026-12-29
### Added
- Generalized `--parallel N` (1..8, automatically clamped to available active virtual audio sinks and pending sessions).
- Auto-discovery and case-insensitive matching for VB-Cable (`CABLE Input`, `CABLE-A..D`, `Hi-Fi Cable`) and VoiceMeeter Banana/Potato (`VoiceMeeter Input`, `VoiceMeeter Aux Input`, `VoiceMeeter VAIO3 Input`) virtual audio endpoints alongside Steam Streaming Speakers & NetEase virtual speaker.
- `--resume` flag for `--sessions` queues (skips sessions with completed `manifest.json`: `stop_reason == "video_ended"`, `silence_alert == false`, `file_bytes > 10KB`).
- `test_11_resume_helper_and_voicemeeter_sink_matching` and `test_12_select_hdu_session_delayed_sidebar_mount`.

### Fixed
- Backported 15-second polling wait in `CDPClient.select_hdu_session()` so newly opened parallel windows wait for HDU's Vue `节次` sidebar to finish rendering before failing.

## [2.2.0] - 2026-12-29
### Added
- `--parallel 2` dual virtual-sink concurrent queue orchestration (2 headless windows + 2 isolated Python worker subprocesses, measured `~3.95x` combined throughput on live HDU lectures with `> 100 dB` channel isolation).
- `--auto-open-course` to click a matching recorded VOD course card on `#/home` via real CDP mouse events before headless handoff.
- `--target-id`, `--out-root`, and `--version` CLI flags.
- `pyproject.toml`, `.gitattributes`, `AGENTS.md`, `CHANGELOG.md`, and GitHub Actions Windows CI workflow.
- Portable synthetic fallback fixtures for `test_01`/`test_02` and end-to-end `test_10_cli_parallel_2_queue_e2e`.

### Fixed
- Automatic cleanup of test temporary artifacts (`tests/_artifacts/`) inside `finally` and `tearDownClass` (zero leaked disk space).
- CI-safe hardware skip guards so all core unit tests pass without virtual audio hardware.

## [2.1.0] - 2026-12-29
### Added
- `--max-lecture-minutes` stop condition based on actual lecture video time.
- Browser-level `create_browser_window_target` / `close_browser_target` helpers and anti-throttling flags.
- Blackboard PTZ camera-pan gate, top-right OSD clock trim, and bright electronic smart-screen filter (`test_08`, `test_09`).
- Guard `require_url_substr` on `handoff_to_headless` so headed browser never closes before reaching `play-center`.

### Fixed
- Cold-start `wait_for_videos(45.0, require_ready=True, wait_hdu_ui=True)` and self-healing config retry in `hdu_capture.py` (prevents early `1.0x` fallback and loading-spinner frames).
- Isolated subprocess teardown to eliminate `ResourceWarning`s in tests.

## [2.0.0] - 2026-12-29
### Added
- One-command `--handoff-headless` / `handoff` subcommand (`--headless=new` + CDP `Page.captureScreenshot`, zero minimization risk).
- Automatic HDU player UI configuration (`双屏` side-by-side + disable fluent mode + `教师1` + target speed + auto-play/auto-pause).
- Adaptive chalkboard ROI detection and temporal-median lecturer silhouette removal.
- Multi-session `--sessions` sequential queue recording and `effective_speed` telemetry.
- Own-browser virtual sink reuse and `pycaw` `COMError` warning suppression.

## [1.0.0] - 2026-12-29
### Added
- Single-device WASAPI loopback recorder with zero-amplitude keepalive and streaming `ffmpeg` MP3 encoding.
- Zero-dependency stdlib WebSocket CDP bridge with dynamic `setSinkId` SPA hook.
- Occluded `PrintWindow(PW_RENDERFULLCONTENT)` capture, Dual-Gate PPT deduplication, chalk contrast enhancement, and `3x2` contact sheets.
