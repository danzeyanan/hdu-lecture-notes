# Changelog

All notable changes to `hdu-lecture-notes` are documented in this file.

## [2.3.4] - 2026-12-29
### Added
- **Near-end auto-stop**: stops cleanly with `stop_reason = "video_ended"` once a lecture pauses/freezes within the last `6.0s` of `duration` (`>= 60s`) for `>= 4.0s`, eliminating silent trailing tails on players that pause 2 seconds before `ended`.
- **Stall auto-nudge & fast-fail**: gently nudges stuck playback (`currentTime += 0.25s`, `play()`) up to 2 times after `20s` without progress, and aborts cleanly with `stop_reason = "stalled_buffering"` if still frozen for `>= 75s` instead of hanging until `--max-minutes`.

## [2.3.3] - 2026-12-29
### Fixed
- **Trusted click-first on HDU**: `CDPClient.select_hdu_session()` calls `Page.bringToFront` + `click_xy` first on `course.hdu.edu.cn` (since HDU's Vue sidebar requires trusted mouse clicks) while keeping single JS `hit.click()` first on mock pages.
- **Strict HDU UI config retry**: `_record_single_session()` requires `hduUiDetected == True` on `course.hdu.edu.cn` so inherited `videoRates=[2]` cannot skip retrying `双屏` + `关闭流畅模式` + `教师1`, and raises retry budget from `2` to `4`.
- **Delayed cloud-resume `from_start` guard**: re-seeks all `<video>` elements to `0` once inside the recording loop if HDU cloud watch progress jumps past `20s` (or jumps `>25s` in one step) within the first `25s` of wall time, resetting bounded delta tracking cleanly.

## [2.3.2] - 2026-12-29
### Fixed
- **Clean single-click session selection** in `CDPClient.select_hdu_session()`: uses one clean JS `hit.click()` (avoiding unfocused `click_xy` misses and triple-clicks), only retries once with `Page.bringToFront` + `click_xy` if the DOM has not switched (`not (selected and ctx_changed)`), increases default timeout to `35.0s`, and logs `<video>` `networkState`/`errorCode` plus empty-state text (`暂无回放`/`暂无视频`) on failure.
- **Accurate parallel error propagation**: child workers write `select_error.json` and return exit code `1` on `select_failed`, and `_run_parallel_queue()` surfaces `status: "select_failed"` + error message in `queue_manifest.json` instead of opaque `missing_manifest`.

## [2.3.1] - 2026-12-29
### Fixed
- **Verified session switching** in `CDPClient.select_hdu_session()`: uses trusted CDP `click_xy`, polls for `.header-left`/URL change plus loaded `<video>` (`readyState >= 2`, `duration > 0`), retries once after `min(8s, wait/2)`, and raises `RuntimeError` instead of silently returning `duration: 0.0`.
- **Dual-video ready gate**: `CDPClient.wait_for_videos(..., min_videos=2)` waits for both PPT & classroom `<video>` streams (`videoWidth > 0`) when `--layout 双屏` is selected so slow cold loads stop capturing loading spinners or missing PPT panes.
- **Staggered parallel launch**: `_run_parallel_queue()` staggers worker subprocess startup by `4.0s` each, and non-spawned workers wait for HDU hydration before clicking sidebar session items.
- **Course card polling**: `open_hdu_course_play_center()` polls `#/home` for up to `15s` before failing while Vue cards finish hydrating.
- **Cloud-resume `from_start` guard & bounded delta tracking**: re-seeks all `<video>` elements to `0` if HDU cloud watch progress jumps past `15s` right after auto-play, and accumulates bounded per-step lecture time (`0 <= delta <= 25s`) so resume jumps cannot trigger premature `--max-lecture-minutes` exits.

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
