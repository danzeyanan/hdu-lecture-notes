# AGENTS.md

Repository guide for human and AI contributors working on `hdu-lecture-notes`.

## When the user wants study notes

Read [the course workflow](skill/hdu-lecture-notes/SKILL.md) first. Use the course and sessions the user requested. Reuse existing notes, homework and recordings before fetching anything. Run the tools yourself and return links to the finished notes. Keep source material unless the user requests cleanup.

Use placeholders in public examples. Keep real course names, instructors, lecture schedules, timestamps, slide references and local fixture names out of tracked files, commit messages and release notes.

## Code map

- `hdu_capture.py` is the CLI. Keep offline notes, cleanup and audit commands usable without media or browser packages.
- `core/mp4_sparse.py`, `core/media_http.py` and `core/video_ingest.py` handle media access and decoding. Browser, audio and image processing live in their respective packages.
- `core/pack.py` prepares study materials. `core/notes_linker.py` and `core/notes_check.py` handle citations, playback links and checks. Keep prompts in `skill/hdu-lecture-notes/references/`.
- `core/capture_state.py`, `core/timeline.py`, `core/audit.py` and `core/clean.py` manage recording versions, time mapping, verification and cleanup.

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
Keep CI on synthetic fixtures and mock servers. For authorized live regression tests, use the course and session chosen for that test. Verify both before capture and write to a fresh `pilot_*/` directory separate from `sessions/`. If the lesson is unavailable, report it and continue offline verification.

```powershell
.\.venv\Scripts\python.exe .\hdu_capture.py --version
.\.venv\Scripts\python.exe -m compileall -q hdu_capture.py core audio browser vision tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
Use `CI=true` to skip hardware-dependent end-to-end tests. Report skipped tests separately from passes. For live comparisons, record response-body bytes, elapsed time, peak memory, audio coverage and missed slide changes.
