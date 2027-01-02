# Changelog

All notable changes to `hdu-lecture-notes` are documented in this file.

## [3.4.0] - 2027-01-02

### Added

- Bundle cited images with `link-notes --bundle-assets`. Use `--detach-audio` to keep timestamps when taking notes offline.
- Preview staged cleanup with `clean`. The `staging`, `slim` and `archive` stages require `--apply` to delete files. Windows uses the Recycle Bin by default.
- Include the study prompts in the Python wheel and verify that the CLI and package versions agree.

### Changed

- Skip loose PNG sheets during `fetch` by default. Rebuild them on demand and filter blank or repeated boards when exporting clean sheets.
- Bound FFmpeg diagnostic buffers, limit audio conversion and splitting time, and release HTTP connections after use.

### Fixed

- Keep the exact image version linked from a note. Preserve review pages used by other notes, drafts and copies.
- Report missing lecture images during export. Protect linked files and annotated slides during cleanup.
- Prevent failed or partial captures from replacing an existing run when its status cannot be read.

## [3.3.0] - 2027-01-02

### Added

- Export lecture audio and slides in upload batches with `pack`. Available sheet formats are PDF, JPG, PNG and a sampled overview.
- Link citations in Markdown to original slides, board images and playback timestamps with `link-notes`. Check study notes with `check-notes --profile personal`.
- Fetch a specific time range into a separate run, optionally without audio. Add per-stage transfer statistics and an option to disable full-download fallback.

### Changed

- Decode thumbnails before full-resolution slides, stream audio into FFmpeg and defer board processing until a frame is retained.
- Keep annotated and cited slides during filtering. Write `sheets --clean` results to `sheets_clean/` so existing references retain their original numbering.
- Check both audio tracks and screen activity before skipping an empty recording.

### Fixed

- Keep audible recordings after intermittent silence. Use recording time for tail trimming before restoring playback speed.
- Check audio contents and export settings before reuse. Refresh regenerated sheets and retire verified stale output parts.
- Resolve audio inside the selected recording directory, including for legacy manifests moved between computers.

## [3.2.0] - 2026-12-30
### Added
- **Separated video duration, audio duration & playable coverage (`media_timing`)** across `core/mp4_sparse.py`, `core/video_ingest.py`, `core/timeline.py`, `core/capture_state.py`, `core/audit.py`, and `core/notes_check.py`:
  - Parses `mvhd` timescale, `edts/elst` (`start_offset_s`), `ctts` display PTS, and expected/received AAC sample counts.
  - Emits `visual_range`, `playable_audio_range`, `audio_covered_sec`, `audio_coverage_ratio`, and `video_only_ranges` (`timeline` schema `1.1.0`).
  - Short audio (`shortfall_s > 1.0`) or incomplete AAC samples can no longer report `complete` or be skipped by `--resume`.
- **Two-pass low-budget adaptive PPT refinement** in `core/mp4_sparse.py` (`_plan_adaptive_refinement_kfs`, budget `max(2 MiB, 10% of coarse PPT wire bytes)`):
  - Targets pre-flip ink frames and same-slide `stsz` frame-size spikes (`>= 25%`), prioritizes candidates across the full lecture, and coalesces skipped priority-1 intervals into compact `visual_blind_spots` windows.
- **Persistent HTTP/1.1 Keep-Alive pool & bounded streaming memory** in `core/mp4_sparse.py`:
  - Thread-local `_KeepAlivePool` (with transparent stale-socket retry and cross-origin credential stripping), bounded sliding-window AAC disk streaming (`tmp_aac` cleaned in `finally`), and 16-frame batched H.264 decoding (`iter_decoded_annexb_keyframes`).

### Fixed
- **Versioned audit cache & safe `promote_run`**: bumped `AUDIT_RULE_VERSION` to `1.1.0`, resolved actual `runs/<id>/audio.mp3` inside `_session_fingerprint`, verified required artifacts before pointer switch, and protected healthy legacy flat `manifest.json` against partial/failed overwrite.
- **HTTP Range safety & RFC 9110 multi-range slicing**: `_http_range_get` checks HTTP status and `Content-Length` before reading body bytes (`0` body reads on unexpected `200`); `_parse_multipart_segments` / `_extract_requested_spans` handle merged and out-of-order segments, reject conflicting overlaps, retry only missing spans, stop on `401`/`403`, and honor `Retry-After` on `429`. Tracks `http` byte counters in `manifest["source_media"]["sparse_stats"]`.
- **Credential & log hygiene**: single-URL scoped cookies in `browser/cdp_bridge.py`, shared cross-origin credential stripping for sparse requests, probes, resumed transfers and full downloads, sanitized URLs/headers in CLI logs, course-header verification before transfer, and visual stream role classification in `smart`/`ppt-only` modes.
- **Clean slide selection & `uint8` wraparound fix** in `vision/slide_dedup.py`:
  - Fixed `uint8` subtraction underflow in `compute_slide_metrics`, `is_black_transition_frame`, and `analyze_frame_diff` by casting inputs to `float32`.
  - Kept separate clean vs genuine-ink candidates; separated bottom/top hover toolbars before computing popup menu bounding boxes so toolbar-spawned and white-on-white context menus are rejected (`overlay_ignored`) without clobbering clean slides or flagging `has_annotations=True`.
  - Suppressed transient Windows desktop / WPS edit-mode frames (up to 4 consecutive frames during pillarboxed slideshows) and kept black fade transitions out of saved slides.
- **Representative slide selection** in `core/audit.py`: prioritizes multi-frame slides and uses endpoint-inclusive spacing when thinning so closing slides are preserved.

## [3.1.0] - 2026-12-30
### Added
- **HTTP byte-range MP4 extraction (`core/mp4_sparse.py`)**
  - Parses remote MP4 `moov` index tables (`stts`, `stsz`, `stsc`, `stco`/`co64`, `stss`, `avcC`, `esds`) over HTTP Range without downloading the full video.
  - Reads probe data, the selected AAC track (ADTS) and sampled H.264 keyframes (Annex-B with SPS/PPS). Transfer volume depends on the source files and sampling settings. Verify audio coverage and brief slide changes separately.
  - On `SparseUnsupportedError`, `fetch` switches to `smart`, which may download both streams. Passing `--keep-videos` requests complete MP4 files.
- **New `fetch` options** include `--stream-mode {sparse,smart,both,ppt-only}` (default `sparse`), `--ppt-interval` (6.0 seconds), `--max-bb-frames` (75) and `--download-workers` (2).
- **Multi-connection parallel HTTP Range downloader** in `core/video_ingest.py` (`connections`, `part_size`, per-chunk retry).

### Fixed
- In `fetch`, wait for `<video>` elements before calling `configure_hdu_player` and redact URL query tokens when printing `select_hdu_session` results.

## [3.0.0] - 2026-12-30
### Added
- **Direct dual-MP4 ingestion & resumable downloader (`ingest`, `fetch`)** in `core/video_ingest.py`:
  - Probes streams with `ffprobe`, estimates PPT and classroom roles from frames and resolution, and compares audio loudness when selecting a track.
  - Extracts mono 44.1 kHz MP3 with `silencedetect` and `volumedetect`, streams RGB24 frames to `SlideDeduplicator` and `BlackboardTracker`, and writes nominal 1× `sync_points`, contact sheets and versioned manifests (`visual_mode="v3_native_mp4"`).
  - Supports resumable HTTP `Range` downloads, temporary MP4 cleanup, `--keep-videos` for fetched files and `--delete-source-videos` for local imports.
- **Browser helpers for muted MP4 fetch** in `browser/cdp_bridge.py`: `--mute-audio` flag, `install_silent_pause_hook()`, `get_media_sources()`, and in-memory `get_cookie_header()`.

### Changed
- The primary workflows are `fetch` for remote MP4 and `ingest` for local files. The `record` command supports authorized playback capture via a WASAPI virtual sink.
- Updated `pyproject.toml` (`3.0.0`, added `core` package) and `.github/workflows/ci.yml` (`compileall` includes `core`; runs `unittest discover -s tests -v`).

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
