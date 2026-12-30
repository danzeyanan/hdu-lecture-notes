# Changelog

All notable changes to `hdu-lecture-notes` are documented in this file.

## [2.4.0] - 2026-12-30
### Added
- **Offline read-only course auditor (`audit`)** in `core/audit.py`: separates audio integrity, timeline coverage, and note link checks, safely migrates legacy absolute paths while rejecting `../` traversal, caches unchanged sessions, selects offline representative slides (retaining 100% cited images), and emits `audit.json` + `待复核.md`.
- **Segmented dual-time timeline & offline player (`timeline`)** in `core/timeline.py`: preserves playback order (never sorts globally by lecture time), splits on rollbacks/jumps/pauses/stationary tails, computes union coverage, returns all candidates for rewatched moments, and writes zero-CDN XSS-escaped `review.html` with 3s pre-roll seeking.
- **Evidence-backed reading plan & validator (`read-plan`, `check-notes`)** in `core/notes_check.py`: plans active audio windows excluding verified silent tails, verifies local links, window coverage, strong-claim evidence backing, `<details>` spoiler safety, and source fingerprint staleness.
- **Pure-Python capture state & versioned run storage** in `core/capture_state.py`: `PlaybackProgressTracker` (injectable clock, nudge-proof stall recovery, 10s near-end window, 15s CDP disconnect abort), `allocate_worker_sinks`, unified `evaluate_capture_status`, and atomic `runs/<run_id>/` + `current.json` pointer updates.
- **CLI flags**: `--current-page`, `--strict-sink`, `--legacy-flat`; lazy-imports Win32/PyAudio/Chrome so offline commands run on pure stdlib.
- **9 new tests** in `tests/test_v24_suite.py` (including Windows headless Chrome B1 fail-closed autoplay blocking E2E).

### Fixed
- **B1 fail-closed audio routing**: `install_audio_sink_hook()` keeps media muted and paused when `setSinkId` fails, is denied, or target sink is missing; hooks native `autoplay`/capture-phase `play`/`playing` and `AudioContext.resume()`; pre-installs on `about:blank` before navigation.
- **B2/B5 audio isolation & failure reporting**: `--strict-sink` forbids cross-worker fallback; `VirtualLoopbackRecorder` tracks dropped frames/chunks, input overflows, structured `silence_spans`, drains `ffmpeg` stderr asynchronously, captures exit code and drain timeout, and reports `audio_ok`.
- **B3/B6 session verification & exit codes**: numeric `--session` verifies selection on HDU unless `--current-page` is passed; `wait_for_videos` failure aborts with `video_not_ready` (gracefully degrading single-video rooms); child workers never unlink parent `stop_file`; stale manifests never mask batch `select_failed`; failures return non-zero exit codes.
- **B4 stall recovery**: runs independently of `readyState >= 2`; synthetic `+0.25s` nudge seeks no longer reset stall timers or nudge counts.
- **Vision & performance**: `WindowHealthMonitor` stops flagging static PPT slides as `fallback_v3` in CDP mode and logs recoverable anomaly intervals; `SlideDeduplicator` preserves 1-frame pre-flip ink annotations and adds OSD clock masking + source classification; `BlackboardTracker` caches temporal median across unchanged frame windows (~50% fewer median ops, bit-identical output).
- **Test gap**: `test_11` now creates a real `>10KB` `audio.mp3` file for its completed fixture and verifies missing-audio directories return `False`.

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
