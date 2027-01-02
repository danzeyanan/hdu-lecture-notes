"""Zero-dependency Chromium launcher & stdlib WebSocket CDP bridge.

Controls the classroom player, captures screenshots and routes media elements
and AudioContext outputs to a dedicated virtual playback device via setSinkId.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_PROFILE_DIR = (
    Path(__file__).resolve().parent.parent / "browser_profile"
)
DEFAULT_CDP_PORT = 9229

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_browser_executable(browser: str = "chrome") -> str:
    order = (
        EDGE_CANDIDATES + CHROME_CANDIDATES
        if browser.lower() == "edge"
        else CHROME_CANDIDATES + EDGE_CANDIDATES
    )
    for path in order:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(
        f"Neither Chrome nor Edge found in standard Windows install paths (requested={browser})."
    )


def seed_media_output_preferences(
    profile_dir: Path,
    origins: list[str] | None = None,
) -> Path:
    """Merge `media_stream_mic=1` exceptions into Default/Preferences safely.

    This allows `navigator.mediaDevices.enumerateDevices()` to reveal real Windows
    `audiooutput` device labels for `setSinkId()` WITHOUT calling `getUserMedia()`
    or opening any microphone. Existing cookies, login tokens, and settings are preserved.
    """
    if origins is None:
        origins = ["https://course.hdu.edu.cn:443,*"]
    def_dir = profile_dir / "Default"
    def_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = def_dir / "Preferences"

    data: dict[str, Any] = {}
    if prefs_path.exists():
        try:
            data = json.loads(prefs_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    profile_sec = data.setdefault("profile", {})
    cs_sec = profile_sec.setdefault("content_settings", {})
    exc_sec = cs_sec.setdefault("exceptions", {})
    mic_sec = exc_sec.setdefault("media_stream_mic", {})

    for origin in origins:
        key = origin if ",*" in origin else f"{origin},*"
        mic_sec[key] = {"setting": 1}

    prefs_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return prefs_path


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def launch_hdu_browser(
    url: str = "https://course.hdu.edu.cn/",
    browser: str = "chrome",
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Path | str | None = None,
    window_size: tuple[int, int] = (1920, 1080),
    window_pos: tuple[int, int] | None = (0, 0),
    extra_origins: list[str] | None = None,
    headless: bool = False,
    no_sandbox: bool = False,
    mute_audio: bool = False,
) -> subprocess.Popen:
    """Launch an isolated Chromium window ready for occluded background capture."""
    exe = find_browser_executable(browser)
    prof = Path(profile_dir) if profile_dir else DEFAULT_PROFILE_DIR
    prof.mkdir(parents=True, exist_ok=True)

    origins = ["https://course.hdu.edu.cn:443,*"]
    if extra_origins:
        origins.extend(extra_origins)
    seed_media_output_preferences(prof, origins=origins)

    cmd = [
        exe,
        f"--user-data-dir={prof}",
        f"--remote-debugging-port={port}",
        f"--window-size={window_size[0]},{window_size[1]}",
        "--disable-backgrounding-occluded-windows",
        "--disable-features=CalculateNativeWinOcclusion",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--autoplay-policy=no-user-gesture-required",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if window_pos is not None:
        cmd.append(f"--window-position={window_pos[0]},{window_pos[1]}")
    if headless:
        cmd.append("--headless=new")
    if mute_audio:
        cmd.append("--mute-audio")
    env_no_sandbox = os.environ.get("HDU_CHROME_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes")
    if no_sandbox or env_no_sandbox:
        cmd.append("--no-sandbox")
    cmd.append(url)

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def list_cdp_targets(port: int = DEFAULT_CDP_PORT, timeout: float = 2.0) -> list[dict[str, Any]]:
    url = f"http://127.0.0.1:{port}/json/list"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_cdp_version(port: int = DEFAULT_CDP_PORT, timeout: float = 2.0) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}/json/version"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def create_browser_window_target(
    port: int,
    url: str,
    width: int = 1920,
    height: int = 1080,
    wait_seconds: float = 10.0,
    sink_keywords: list[str] | None = None,
) -> dict[str, Any]:
    """Open a new top-level browser window via CDP Target.createTarget (same session).

    When `sink_keywords` is provided, opens `about:blank` first, installs the fail-closed
    `setSinkId` hook via `Page.addScriptToEvaluateOnNewDocument`, and THEN navigates to `url`
    so zero unrouted audio leaks on page load.
    """
    ver = get_cdp_version(port=port, timeout=3.0)
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError(f"Browser webSocketDebuggerUrl missing on port {port}")
    initial_url = "about:blank" if sink_keywords else url
    bclient = CDPClient(ws_url, timeout=8.0)
    try:
        res = bclient.send(
            "Target.createTarget",
            {
                "url": initial_url,
                "newWindow": True,
                "width": int(width),
                "height": int(height),
            },
        )
        target_id = str(res.get("targetId") or "")
    finally:
        bclient.close()
    if not target_id:
        raise RuntimeError("Target.createTarget returned empty targetId")

    deadline = time.monotonic() + wait_seconds
    created_tgt = None
    while time.monotonic() < deadline:
        try:
            for t in list_cdp_targets(port=port, timeout=1.5):
                if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                    created_tgt = t
                    break
            if created_tgt is not None:
                break
        except Exception:
            pass
        time.sleep(0.2)
    if created_tgt is None:
        raise RuntimeError(f"Created target {target_id} did not become debuggable within {wait_seconds:.1f}s")

    if sink_keywords:
        c = CDPClient(created_tgt["webSocketDebuggerUrl"], timeout=12.0)
        try:
            c.enable_page()
            c.install_audio_sink_hook(sink_keywords)
            c.navigate(url)
        finally:
            c.close()
    return created_tgt


def close_browser_target(port: int, target_id: str) -> bool:
    """Close a single browser tab/window target via CDP Target.closeTarget."""
    try:
        ver = get_cdp_version(port=port, timeout=2.0)
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            return False
        bclient = CDPClient(ws_url, timeout=5.0)
        try:
            res = bclient.send("Target.closeTarget", {"targetId": target_id})
            return bool(res.get("success", True))
        finally:
            bclient.close()
    except Exception:
        return False


def _find_profile_browser_procs(profile_dir: Path) -> list[Any]:
    try:
        import psutil
    except Exception:
        return []
    needle = str(profile_dir.resolve()).lower()
    hits = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in ("chrome.exe", "msedge.exe"):
                continue
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if needle in cmdline:
                hits.append(proc)
        except Exception:
            continue
    return hits


def close_cdp_browser(
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Path | str | None = None,
    wait_seconds: float = 8.0,
) -> bool:
    """Gracefully close only the isolated CDP browser and wait for profile locks."""
    prof = Path(profile_dir) if profile_dir else None
    sent_close = False
    try:
        ver = get_cdp_version(port=port, timeout=1.5)
        ws_url = ver.get("webSocketDebuggerUrl")
        if ws_url:
            client = CDPClient(ws_url, timeout=4.0)
            try:
                client.send("Browser.close")
                sent_close = True
            except Exception:
                pass
            finally:
                client.close()
    except Exception:
        pass

    deadline = time.monotonic() + wait_seconds
    terminated_fallback = False
    while time.monotonic() < deadline:
        cdp_alive = False
        try:
            get_cdp_version(port=port, timeout=0.6)
            cdp_alive = True
        except Exception:
            cdp_alive = False

        prof_procs = _find_profile_browser_procs(prof) if prof is not None else []
        if not cdp_alive and not prof_procs:
            time.sleep(0.4)
            return sent_close or not terminated_fallback

        if not terminated_fallback and (time.monotonic() + wait_seconds - deadline) >= 5.0:
            terminated_fallback = True
            for proc in prof_procs:
                try:
                    proc.terminate()
                except Exception:
                    pass
        time.sleep(0.2)

    if prof is not None:
        for proc in _find_profile_browser_procs(prof):
            try:
                proc.kill()
            except Exception:
                pass
    time.sleep(0.4)
    return sent_close


def handoff_to_headless(
    port: int = DEFAULT_CDP_PORT,
    url_match: str = "course.hdu.edu.cn",
    browser: str = "chrome",
    profile_dir: Path | str | None = None,
    window_size: tuple[int, int] = (1920, 1080),
    url_override: str | None = None,
    extra_origins: list[str] | None = None,
    require_url_substr: str = "",
    no_sandbox: bool = False,
    sink_keywords: list[str] | None = None,
    mute_audio: bool = False,
) -> tuple[subprocess.Popen, str]:
    """Read active play-center URL, close headed Chrome cleanly, relaunch headless.

    When `sink_keywords` is provided, launches on `about:blank`, installs the fail-closed
    `setSinkId` hook on the blank document, and THEN navigates to `active_url`.
    """
    prof = Path(profile_dir) if profile_dir else DEFAULT_PROFILE_DIR
    if url_override:
        active_url = url_override
        try:
            close_cdp_browser(port=port, profile_dir=prof, wait_seconds=6.0)
        except Exception:
            pass
    else:
        target = find_page_target(port=port, url_match=url_match, wait_seconds=5.0)
        active_url = str(target.get("url") or "https://course.hdu.edu.cn/")
        if require_url_substr and require_url_substr not in active_url:
            raise RuntimeError(
                f"Current tab is not '{require_url_substr}' (url={active_url[:80]}); "
                "kept headed browser open so login is preserved."
            )
        close_cdp_browser(port=port, profile_dir=prof, wait_seconds=8.0)

    launch_url = "about:blank" if sink_keywords else active_url
    proc = launch_hdu_browser(
        url=launch_url,
        browser=browser,
        port=port,
        profile_dir=prof,
        window_size=window_size,
        extra_origins=extra_origins,
        headless=True,
        no_sandbox=no_sandbox,
        mute_audio=mute_audio,
    )
    if sink_keywords:
        blank_tgt = find_page_target(port=port, url_match="", wait_seconds=15.0)
        c = CDPClient(blank_tgt["webSocketDebuggerUrl"], timeout=12.0)
        try:
            c.enable_page()
            c.install_audio_sink_hook(sink_keywords)
            c.navigate(active_url)
        finally:
            c.close()
    find_page_target(
        port=port,
        url_match=url_match if not url_override else "",
        wait_seconds=15.0,
    )
    return proc, active_url


def find_page_target(
    port: int = DEFAULT_CDP_PORT,
    url_match: str = "course.hdu.edu.cn",
    wait_seconds: float = 10.0,
    target_id: str = "",
) -> dict[str, Any]:
    deadline = time.monotonic() + wait_seconds
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            targets = list_cdp_targets(port=port, timeout=1.5)
            pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            if target_id:
                exact = [t for t in pages if t.get("id") == target_id]
                if exact:
                    return exact[0]
                time.sleep(0.2)
                continue
            if url_match:
                matched = [t for t in pages if url_match in (t.get("url") or "")]
                if matched:
                    matched.sort(
                        key=lambda t: (
                            0 if "play-center" in (t.get("url") or "") else 1,
                            0 if "list-video" not in (t.get("url") or "") else 1,
                        )
                    )
                    return matched[0]
            if pages and not url_match:
                pages.sort(
                    key=lambda t: 0 if "play-center" in (t.get("url") or "") else 1
                )
                return pages[0]
        except Exception as exc:
            last_err = exc
        time.sleep(0.2)
    raise RuntimeError(
        f"No CDP page target found on port {port} matching '{url_match or target_id}' "
        f"within {wait_seconds:.1f}s (last_err={last_err})."
    )


def open_hdu_course_play_center(
    port: int = DEFAULT_CDP_PORT,
    course_keyword: str = "",
    wait_seconds: float = 12.0,
) -> str:
    """Open a recorded VOD course card from `#/home` via real CDP mouse click.

    Returns the resulting `#/play-center` URL.
    """
    if not course_keyword:
        raise ValueError("course_keyword is required for open_hdu_course_play_center")

    targets = [t for t in list_cdp_targets(port) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    # Reuse an already-open play-center tab matching this course
    for t in targets:
        if "play-center" in (t.get("url") or ""):
            c = CDPClient(t["webSocketDebuggerUrl"], timeout=8.0)
            try:
                header = str(c.evaluate("(document.querySelector('.header-left')?.innerText || '')") or "")
                if course_keyword in header:
                    return str(t.get("url"))
            except Exception:
                pass
            finally:
                c.close()

    home_tgt = next((t for t in targets if "#/home" in (t.get("url") or "")), None)
    if not home_tgt:
        home_tgt = next((t for t in targets if "course.hdu.edu.cn" in (t.get("url") or "")), None)
    if not home_tgt:
        raise RuntimeError(f"No course.hdu.edu.cn tab found on port {port} to open '{course_keyword}'.")

    before_ids = {t["id"] for t in targets}
    pos = None
    find_deadline = time.monotonic() + 15.0
    c = CDPClient(home_tgt["webSocketDebuggerUrl"], timeout=10.0)
    try:
        c.enable_page()
        c.install_audio_sink_hook(["Steam Streaming Speakers", "网易虚拟音频设备"])
        if "#/home" not in str(c.evaluate("location.href") or ""):
            c.navigate("https://course.hdu.edu.cn/#/home")
            time.sleep(2.0)
        while True:
            pos = c.evaluate(
                f"""(() => {{
                    const kw = {json.dumps(course_keyword, ensure_ascii=False)};
                    const cards = Array.from(document.querySelectorAll('.lesson-card.card-item'))
                        .filter(el => {{
                            const t = (el.innerText || '');
                            return t.includes(kw) && t.includes('共') && t.includes('节');
                        }});
                    if (!cards.length) return null;
                    const card = cards[0];
                    card.scrollIntoView({{ block: 'center' }});
                    const inner = card.querySelector('.course-title') || card.querySelector('.img-top') || card;
                    const r = inner.getBoundingClientRect();
                    return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};
                }})()"""
            )
            if pos:
                break
            if time.monotonic() >= find_deadline:
                raise RuntimeError(f"Recorded course card matching '{course_keyword}' not found on #/home.")
            time.sleep(0.5)
        time.sleep(0.3)
        c.click_xy(float(pos["x"]), float(pos["y"]))
    finally:
        c.close()

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        cur_targets = [t for t in list_cdp_targets(port) if t.get("type") == "page"]
        pc = next((t for t in cur_targets if "play-center" in (t.get("url") or "")), None)
        if pc:
            found_url = str(pc.get("url"))
            if pc["id"] not in before_ids and any("#/home" in (t.get("url") or "") for t in cur_targets):
                close_browser_target(port, pc["id"])
                time.sleep(0.3)
            return found_url
        time.sleep(0.35)
    raise RuntimeError(f"Timed out waiting for play-center after clicking '{course_keyword}'.")


class CDPClient:
    """Minimal pure-stdlib RFC 6455 WebSocket client for localhost CDP."""

    def __init__(self, ws_url: str, timeout: float = 8.0):
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Unsupported CDP WebSocket URL: {ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly.")
            resp += chunk
        header_part, rest = resp.split(b"\r\n\r\n", 1)
        if b" 101 " not in header_part.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"CDP WebSocket handshake failed: {header_part[:200]!r}")
        self._buf = rest
        self._id = 0
        self._lock = threading.Lock()
        self._closed = False

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket closed.")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> tuple[int, bytes]:
        frag_opcode = 0
        frag_parts: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(ln) if ln else b""
            if masked:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                raise EOFError("CDP WebSocket close frame received.")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x0:  # continuation
                frag_parts.append(data)
                if fin:
                    return frag_opcode, b"".join(frag_parts)
                continue
            if fin:
                return opcode, data
            frag_opcode = opcode
            frag_parts = [data]

    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("CDPClient is closed.")
            self._id += 1
            req_id = self._id
            payload = json.dumps(
                {"id": req_id, "method": method, "params": params or {}}
            ).encode("utf-8")
            self._send_frame(0x1, payload)
            while True:
                opcode, data = self._recv_message()
                if opcode != 0x1:
                    continue
                msg = json.loads(data.decode("utf-8"))
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise RuntimeError(f"CDP error for {method}: {msg['error']}")
                    return msg.get("result", {})

    def enable_page(self) -> None:
        self.send("Page.enable")

    def navigate(self, url: str) -> None:
        self.send("Page.navigate", {"url": url})

    def click_xy(self, x: float, y: float) -> None:
        """Dispatch a real mouse click at CSS viewport coordinates."""
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": float(x), "y": float(y)})
        time.sleep(0.08)
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": float(x), "y": float(y), "button": "left", "clickCount": 1},
        )
        time.sleep(0.08)
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": float(x), "y": float(y), "button": "left", "clickCount": 1},
        )

    def capture_screenshot_pil(self, fmt: str = "png"):
        """Capture the exact CSS viewport via CDP `Page.captureScreenshot`."""
        import io

        from PIL import Image

        res = self.send("Page.captureScreenshot", {"format": fmt})
        raw = base64.b64decode(res["data"])
        with Image.open(io.BytesIO(raw)) as im:
            return im.convert("RGB")

    def evaluate(self, expression: str, await_promise: bool = False) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        exc = res.get("exceptionDetails")
        if exc:
            raise RuntimeError(f"JS evaluation error: {exc.get('text', exc)}")
        return res.get("result", {}).get("value")

    def install_audio_sink_hook(
        self,
        target_keywords: list[str],
        strict: bool = False,
    ) -> dict[str, Any]:
        """Inject fail-closed setSinkId routing hook for new & existing media elements.

        Guarantees zero unmuted playback on default speakers when routing fails, is denied,
        or the target device is missing: elements stay muted and paused until `sinkId` matches.
        """
        kw_json = json.dumps(target_keywords, ensure_ascii=False)
        strict_js = "true" if strict else "false"
        hook_js = f"""
        (() => {{
          const TARGETS = {kw_json};
          const STRICT = {strict_js};
          if (!window.__hduSinkState) {{
            window.__hduSinkState = {{
              installed: false,
              boundCount: 0,
              blockedCount: 0,
              audioContextBlocked: 0,
              strictMode: STRICT,
              targetLabel: null,
              sinkId: null,
              lastError: null,
              availableOutputs: [],
              audioContextHooked: false,
              routeVerified: false,
            }};
          }}
          window.__hduSinkTargets = TARGETS;
          const state = window.__hduSinkState;
          state.strictMode = STRICT;

          let cachedPromise = null;
          function resolveSink(forceRefresh) {{
            if (forceRefresh || !cachedPromise) {{
              cachedPromise = (async () => {{
                if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {{
                  state.lastError = 'enumerateDevices_unavailable';
                  state.sinkId = null;
                  state.routeVerified = false;
                  return null;
                }}
                const devs = await navigator.mediaDevices.enumerateDevices();
                const outs = devs.filter(d => d.kind === 'audiooutput');
                state.availableOutputs = outs.map(d => d.label || '(unlabeled)');
                for (const kw of (window.__hduSinkTargets || TARGETS)) {{
                  const kwLow = String(kw || '').toLowerCase();
                  if (!kwLow) continue;
                  const exact = outs.find(d => d.label && d.label.toLowerCase() === kwLow);
                  const hit = exact || outs.find(d => d.label && d.label.toLowerCase().includes(kwLow));
                  if (hit && hit.deviceId) {{
                    state.sinkId = hit.deviceId;
                    state.targetLabel = hit.label;
                    state.lastError = null;
                    return hit.deviceId;
                  }}
                }}
                state.sinkId = null;
                state.targetLabel = null;
                state.routeVerified = false;
                state.lastError = 'target_sink_not_found';
                return null;
              }})().catch(err => {{
                state.sinkId = null;
                state.routeVerified = false;
                state.lastError = String(err);
                return null;
              }});
            }}
            return cachedPromise;
          }}

          function rememberDesiredMuted(el) {{
            if (el && typeof el.__hduDesiredMuted === 'undefined') {{
              el.__hduDesiredMuted = Boolean(el.muted);
            }}
          }}

          function isElementBound(el) {{
            return Boolean(el && state.sinkId && el.sinkId === state.sinkId && el.__hduSinkBound === true);
          }}

          function blockElement(el, reason) {{
            if (!el) return false;
            rememberDesiredMuted(el);
            try {{ el.muted = true; }} catch (_e) {{}}
            try {{ if (!el.paused) el.pause(); }} catch (_e) {{}}
            el.__hduSinkBound = false;
            state.blockedCount += 1;
            if (reason) state.lastError = reason;
            return false;
          }}

          async function routeMediaEl(el) {{
            if (!el) return false;
            rememberDesiredMuted(el);
            if (typeof el.setSinkId !== 'function') {{
              return blockElement(el, 'setSinkId_unsupported');
            }}
            if (isElementBound(el)) {{
              return true;
            }}
            if (el.__hduRoutingPromise) {{
              return el.__hduRoutingPromise;
            }}
            try {{ el.muted = true; }} catch (_e) {{}}
            el.__hduRoutingPromise = (async () => {{
              try {{
                const sinkId = await resolveSink(false);
                if (!sinkId) {{
                  return blockElement(el, state.lastError || 'target_sink_not_found');
                }}
                if (el.sinkId !== sinkId) {{
                  await el.setSinkId(sinkId);
                  if (el.sinkId === sinkId) {{
                    state.boundCount += 1;
                  }}
                }}
                if (el.sinkId !== sinkId) {{
                  return blockElement(el, 'sinkId_mismatch_after_set');
                }}
                el.__hduSinkBound = true;
                state.routeVerified = true;
                state.lastError = null;
                if (el.__hduDesiredMuted === false) {{
                  try {{ el.muted = false; }} catch (_e) {{}}
                }}
                return true;
              }} catch (err) {{
                // Ignore transient AbortError if a second route superseded it and succeeded
                if (state.sinkId && el.sinkId === state.sinkId) {{
                  el.__hduSinkBound = true;
                  state.routeVerified = true;
                  state.lastError = null;
                  if (el.__hduDesiredMuted === false) {{
                    try {{ el.muted = false; }} catch (_e) {{}}
                  }}
                  return true;
                }}
                return blockElement(el, String(err));
              }} finally {{
                el.__hduRoutingPromise = null;
              }}
            }})();
            return el.__hduRoutingPromise;
          }}

          if (!state.installed) {{
            state.installed = true;

            // Fail-closed play() wrapper: NEVER unmutes or calls origPlay unless sinkId is verified.
            const origPlay = HTMLMediaElement.prototype.play;
            HTMLMediaElement.prototype.play = function(...args) {{
              const el = this;
              rememberDesiredMuted(el);
              if (isElementBound(el)) {{
                return origPlay.apply(el, args);
              }}
              try {{ el.muted = true; }} catch (_e) {{}}
              return routeMediaEl(el).then(ok => {{
                if (!ok || !isElementBound(el)) {{
                  blockElement(el, state.lastError || 'route_blocked');
                  return Promise.reject(new DOMException(
                    'Blocked unrouted audio playback: ' + (state.lastError || 'route_failed'),
                    'NotAllowedError'
                  ));
                }}
                return origPlay.apply(el, args);
              }});
            }};

            // Intercept native autoplay / direct play events before unrouted audio leaks.
            const guardEvent = (ev) => {{
              const el = ev.target;
              if (!el || (el.tagName !== 'VIDEO' && el.tagName !== 'AUDIO')) return;
              if (isElementBound(el)) return;
              rememberDesiredMuted(el);
              try {{ el.muted = true; }} catch (_e) {{}}
              try {{ el.pause(); }} catch (_e) {{}}
              state.blockedCount += 1;
              routeMediaEl(el).then(ok => {{
                if (ok && isElementBound(el) && el.__hduDesiredMuted === false) {{
                  try {{ el.muted = false; }} catch (_e) {{}}
                  origPlay.call(el).catch(() => {{}});
                }}
              }});
            }};
            document.addEventListener('play', guardEvent, true);
            document.addEventListener('playing', guardEvent, true);

            // Wrap load() to proactively re-bind after source resets.
            const origLoad = HTMLMediaElement.prototype.load;
            HTMLMediaElement.prototype.load = function(...args) {{
              rememberDesiredMuted(this);
              this.__hduSinkBound = false;
              try {{ this.muted = true; }} catch (_e) {{}}
              const res = origLoad.apply(this, args);
              routeMediaEl(this);
              return res;
            }};

            // Wrap document.createElement to catch off-DOM media elements early.
            const origCreate = document.createElement.bind(document);
            document.createElement = function(tagName, options) {{
              const el = origCreate(tagName, options);
              if (typeof tagName === 'string') {{
                const t = tagName.toLowerCase();
                if (t === 'video' || t === 'audio') {{
                  rememberDesiredMuted(el);
                  try {{ el.muted = true; }} catch (_e) {{}}
                  routeMediaEl(el);
                }}
              }}
              return el;
            }};

            // Fail-closed AudioContext / webkitAudioContext hook.
            const AC = window.AudioContext || window.webkitAudioContext;
            if (AC && AC.prototype) {{
              const origResume = AC.prototype.resume;
              AC.prototype.resume = function(...args) {{
                const ctx = this;
                if (typeof ctx.setSinkId !== 'function') {{
                  state.audioContextBlocked += 1;
                  state.lastError = state.lastError || 'audiocontext_setsinkid_unsupported';
                  return Promise.reject(new DOMException(
                    'Blocked unrouted AudioContext resume (setSinkId unsupported)',
                    'NotAllowedError'
                  ));
                }}
                return resolveSink(false).then(sinkId => {{
                  if (!sinkId) {{
                    state.audioContextBlocked += 1;
                    state.lastError = state.lastError || 'target_sink_not_found';
                    return Promise.reject(new DOMException(
                      'Blocked unrouted AudioContext resume (sink missing)',
                      'NotAllowedError'
                    ));
                  }}
                  if (ctx.sinkId === sinkId) {{
                    ctx.__hduSinkBound = true;
                    return origResume.apply(ctx, args);
                  }}
                  return ctx.setSinkId(sinkId).then(() => {{
                    if (ctx.sinkId !== sinkId) {{
                      state.audioContextBlocked += 1;
                      throw new Error('audiocontext_sinkid_mismatch');
                    }}
                    ctx.__hduSinkBound = true;
                    return origResume.apply(ctx, args);
                  }}, err => {{
                    state.audioContextBlocked += 1;
                    state.lastError = String(err);
                    throw err;
                  }});
                }});
              }};
              state.audioContextHooked = typeof AC.prototype.setSinkId === 'function';
            }}

            // MutationObserver catches dynamically swapped SPA <video>/<audio> nodes.
            const startObserver = () => {{
              const root = document.documentElement || document;
              const mo = new MutationObserver(muts => {{
                for (const m of muts) {{
                  for (const n of m.addedNodes) {{
                    if (n && n.nodeType === 1) {{
                      if (n.matches && n.matches('video,audio')) {{
                        rememberDesiredMuted(n);
                        if (!isElementBound(n)) {{ try {{ n.muted = true; }} catch (_e) {{}} }}
                        routeMediaEl(n);
                      }}
                      if (n.querySelectorAll) {{
                        n.querySelectorAll('video,audio').forEach(el => {{
                          rememberDesiredMuted(el);
                          if (!isElementBound(el)) {{ try {{ el.muted = true; }} catch (_e) {{}} }}
                          routeMediaEl(el);
                        }});
                      }}
                    }}
                  }}
                }}
              }});
              mo.observe(root, {{ childList: true, subtree: true }});
            }};
            if (document.documentElement) {{
              startObserver();
            }} else {{
              document.addEventListener('DOMContentLoaded', startObserver, {{ once: true }});
            }}
          }}

          // Bind any already-present media elements immediately (pausing first if unrouted).
          return resolveSink(true).then(async (sinkId) => {{
            const els = Array.from(document.querySelectorAll('video,audio'));
            for (const el of els) {{
              rememberDesiredMuted(el);
              if (!sinkId) {{
                blockElement(el, state.lastError || 'target_sink_not_found');
              }} else {{
                if (!isElementBound(el)) {{
                  try {{ el.muted = true; }} catch (_e) {{}}
                  try {{ if (!el.paused) el.pause(); }} catch (_e) {{}}
                }}
                await routeMediaEl(el);
              }}
            }}
            return state;
          }});
        }})();
        """
        self.send("Page.addScriptToEvaluateOnNewDocument", {"source": hook_js})
        state = self.evaluate(hook_js, await_promise=True)
        return state or {}

    def get_player_telemetry(self) -> dict[str, Any]:
        """Read player geometry, playback progress and audio routing state."""
        js = """
        (() => {
          const vids = Array.from(document.querySelectorAll('video')).map((v, idx) => {
            const r = v.getBoundingClientRect();
            return {
              index: idx,
              id: v.id || '',
              rectCss: { x: r.left, y: r.top, w: r.width, h: r.height },
              videoWidth: v.videoWidth || 0,
              videoHeight: v.videoHeight || 0,
              currentTime: Number.isFinite(v.currentTime) ? v.currentTime : 0,
              duration: Number.isFinite(v.duration) ? v.duration : 0,
              playbackRate: v.playbackRate || 1,
              paused: Boolean(v.paused),
              ended: Boolean(v.ended),
              seeking: Boolean(v.seeking),
              muted: Boolean(v.muted),
              volume: typeof v.volume === 'number' ? v.volume : 1,
              readyState: v.readyState || 0,
              networkState: v.networkState || 0,
              totalVideoFrames: (typeof v.getVideoPlaybackQuality === 'function'
                ? (v.getVideoPlaybackQuality().totalVideoFrames || 0)
                : (v.webkitDecodedFrameCount || 0)),
              sinkBound: Boolean(v.__hduSinkBound),
              hasSinkId: Boolean(v.sinkId && v.sinkId !== ''),
              sinkIdMatched: Boolean(window.__hduSinkState && window.__hduSinkState.sinkId && v.sinkId === window.__hduSinkState.sinkId),
            };
          });
          return {
            title: document.title || '',
            urlOrigin: location.origin || '',
            dpr: window.devicePixelRatio || 1,
            innerW: window.innerWidth || 0,
            innerH: window.innerHeight || 0,
            outerW: window.outerWidth || 0,
            outerH: window.outerHeight || 0,
            visibilityState: document.visibilityState || 'visible',
            videos: vids,
            sinkState: window.__hduSinkState || null,
          };
        })()
        """
        return self.evaluate(js, await_promise=False) or {}

    def wait_for_videos(
        self,
        timeout: float = 45.0,
        require_ready: bool = True,
        wait_hdu_ui: bool = True,
        min_videos: int = 1,
    ) -> bool:
        """Poll until at least one `<video>` has duration > 0 (and HDU UI controls if on HDU).

        When `min_videos >= 2` on `course.hdu.edu.cn`, also waits (up to `min(timeout, 25.0)`s)
        for at least 2 `<video>` elements with `videoWidth > 0`.
        """
        start = time.monotonic()
        deadline = start + timeout
        dual_deadline = start + min(timeout, 25.0)
        min_ready = 2 if require_ready else 1
        while time.monotonic() < deadline:
            try:
                tel = self.get_player_telemetry()
                vids = tel.get("videos", []) if tel else []
                vid_ok = any(
                    (float(v.get("duration", 0) or 0) > 0 and int(v.get("readyState", 0) or 0) >= min_ready)
                    for v in vids
                )
                if vid_ok:
                    origin = str(tel.get("urlOrigin") or "")
                    is_hdu = "course.hdu.edu.cn" in origin
                    if wait_hdu_ui and is_hdu:
                        ui_ok = bool(
                            self.evaluate(
                                "Boolean(document.querySelector('.control-popper'))",
                                await_promise=False,
                            )
                        )
                        if not ui_ok:
                            time.sleep(0.35)
                            continue
                    if min_videos >= 2 and is_hdu and time.monotonic() < dual_deadline:
                        active_dims = sum(1 for v in vids if int(v.get("videoWidth", 0) or 0) > 0)
                        if active_dims < min_videos:
                            time.sleep(0.35)
                            continue
                    return True
            except Exception:
                pass
            time.sleep(0.35)
        return False

    def configure_hdu_player(
        self,
        speed: float | None = 2.0,
        channel: str = "教师1",
        layout: str = "双屏",
        from_start: bool = False,
    ) -> dict[str, Any]:
        """Configure HDU Smart Classroom player controls via DOM clicks."""
        speed_label = f"{float(speed):g}X" if speed is not None else None
        payload = json.dumps(
            {
                "speed": float(speed) if speed is not None else None,
                "speedLabel": speed_label,
                "channel": channel or "",
                "layout": layout or "",
                "fromStart": bool(from_start),
            },
            ensure_ascii=False,
        )
        js = f"""
        (async () => {{
          const cfg = {payload};
          const sleep = ms => new Promise(r => setTimeout(r, ms));
          const res = {{
            hduUiDetected: Boolean(document.querySelector('.video-layout-row, .control-popper')),
            layoutClicked: false,
            splitClicked: false,
            fluentDisabled: false,
            channelClicked: false,
            speedClicked: false,
            videoRates: [],
            fromStartApplied: false,
          }};

          if (cfg.layout === '双屏') {{
            const rows = Array.from(document.querySelectorAll('.video-layout-row'));
            for (const row of rows) {{
              const lbl = (row.querySelector('.video-layout-row__label')?.textContent || '').trim();
              if (lbl.includes('屏幕数量')) {{
                const btn = Array.from(row.querySelectorAll('button.video-layout-segment__item'))
                  .find(b => (b.textContent || '').trim() === '双屏');
                if (btn) {{
                  if (!btn.classList.contains('active')) {{ btn.click(); await sleep(200); }}
                  res.layoutClicked = true;
                }}
              }} else if (lbl.includes('布局模式')) {{
                const btn = Array.from(row.querySelectorAll('button.video-layout-segment__item--icon'))
                  .find(b => {{
                    const use = b.querySelector('use');
                    const href = use ? (use.getAttribute('href') || use.getAttribute('xlink:href') || '') : '';
                    return href === '#icon-split-icon' || b.innerHTML.includes('icon-split-icon');
                  }});
                if (btn) {{
                  if (!btn.classList.contains('active')) {{ btn.click(); await sleep(250); }}
                  res.splitClicked = true;
                }}
              }} else if (lbl.includes('流畅模式')) {{
                const btn = Array.from(row.querySelectorAll('button.video-layout-segment__item'))
                  .find(b => (b.textContent || '').trim() === '关闭');
                if (btn) {{
                  if (!btn.classList.contains('active')) {{ btn.click(); await sleep(150); }}
                  res.fluentDisabled = true;
                }}
              }}
            }}
          }}

          const poppers = Array.from(document.querySelectorAll('.control-popper'));
          if (cfg.channel) {{
            const chPop = poppers.find(p => (p.querySelector('.popper-text')?.textContent || '').trim() === '声道');
            if (chPop) {{
              const li = Array.from(chPop.querySelectorAll('.popper-ul > li'))
                .find(el => (el.textContent || '').trim() === cfg.channel);
              if (li) {{
                if (!li.classList.contains('active')) {{ li.click(); await sleep(200); }}
                res.channelClicked = true;
              }}
            }}
          }}

          if (cfg.speed !== null && cfg.speedLabel) {{
            const spPop = poppers.find(p => (p.querySelector('.popper-text')?.textContent || '').trim() === '倍速');
            if (spPop) {{
              const li = Array.from(spPop.querySelectorAll('.popper-ul > li'))
                .find(el => (el.textContent || '').trim().toUpperCase() === cfg.speedLabel.toUpperCase());
              if (li) {{
                if (!li.classList.contains('active')) {{ li.click(); }}
                res.speedClicked = true;
              }}
            }}
            await sleep(250);
            for (const v of document.querySelectorAll('video')) {{
              if (Math.abs((v.playbackRate || 1) - cfg.speed) > 0.05) {{
                try {{ v.playbackRate = cfg.speed; }} catch (_e) {{}}
              }}
            }}
          }}

          if (cfg.fromStart) {{
            for (const v of document.querySelectorAll('video')) {{
              try {{ v.currentTime = 0; res.fromStartApplied = true; }} catch (_e) {{}}
            }}
          }}

          res.videoRates = Array.from(document.querySelectorAll('video')).map(v => v.playbackRate || 1);
          res.layoutVerified = Boolean(cfg.layout !== '双屏' || (res.layoutClicked && res.splitClicked));
          res.channelVerified = Boolean(!cfg.channel || res.channelClicked);
          res.speedVerified = Boolean(
            cfg.speed === null
            || (res.videoRates.length > 0 && res.videoRates.every(r => Math.abs(r - cfg.speed) <= 0.05))
          );
          return res;
        }})()
        """
        return self.evaluate(js, await_promise=True) or {}

    def set_playback_state(self, playing: bool) -> dict[str, Any]:
        """Start or pause playback using HDU UI `.play-btn` first, falling back to `<video>`."""
        want_play = "true" if playing else "false"
        js = f"""
        (async () => {{
          const wantPlay = {want_play};
          const sleep = ms => new Promise(r => setTimeout(r, ms));
          const vids = Array.from(document.querySelectorAll('video'));
          if (!vids.length) return {{ ok: false, reason: 'no_videos' }};
          const primary = vids.reduce((a, b) => ((b.duration || 0) > (a.duration || 0) ? b : a), vids[0]);
          let usedBtn = false;
          const btn = document.querySelector('.control-btn.play-btn');
          if (btn && (Boolean(primary.paused) === wantPlay)) {{
            btn.click();
            usedBtn = true;
            await sleep(300);
          }}
          for (const v of vids) {{
            if (wantPlay && v.paused) {{
              try {{ await v.play(); }} catch (_e) {{}}
            }} else if (!wantPlay && !v.paused) {{
              try {{ v.pause(); }} catch (_e) {{}}
            }}
          }}
          await sleep(120);
          return {{
            ok: true,
            usedBtn,
            pausedStates: vids.map(v => Boolean(v.paused)),
          }};
        }})()
        """
        return self.evaluate(js, await_promise=True) or {}

    def list_hdu_sessions(self) -> list[dict[str, Any]]:
        """List session entries from HDU's right-hand `节次` sidebar."""
        js = """
        (() => {
          const tabs = Array.from(document.querySelectorAll('.right-pane .tab-item'));
          const secTab = tabs.find(t => (t.textContent || '').trim() === '节次');
          if (secTab && !secTab.classList.contains('active')) {
            secTab.click();
          }
          const items = Array.from(document.querySelectorAll('.course-list-wrapper .list-item'));
          return items.map(el => {
            const idxText = (el.querySelector('.list-index .index')?.textContent || '').trim();
            const title = (el.querySelector('.list-item__right-top .title')?.textContent || '').trim();
            const meta = (el.querySelector('.list-item__right-bottom .bottom-left')?.textContent || '').trim();
            const parsed = parseInt(idxText, 10);
            return {
              num: Number.isFinite(parsed) ? parsed : null,
              indexText: idxText,
              title,
              meta,
              selected: el.classList.contains('selected'),
            };
          }).filter(x => x.num !== null);
        })()
        """
        return self.evaluate(js, await_promise=False) or []

    def select_hdu_session(self, session_num: int, wait_seconds: float = 35.0) -> dict[str, Any]:
        """Click session `session_num` in the HDU `节次` sidebar and verify the switch completed."""
        probe_js = f"""
        (() => {{
          const targetNum = {int(session_num)};
          const tabs = Array.from(document.querySelectorAll('.right-pane .tab-item'));
          const secTab = tabs.find(t => (t.textContent || '').trim() === '节次');
          if (secTab && !secTab.classList.contains('active')) {{
            secTab.click();
          }}
          const items = Array.from(document.querySelectorAll('.course-list-wrapper .list-item'));
          const hit = items.find(el => {{
            const txt = (el.querySelector('.list-index .index')?.textContent || '').trim();
            return parseInt(txt, 10) === targetNum;
          }});
          if (!hit) return {{ found: false, origin: location.origin || '' }};
          const title = (hit.querySelector('.list-item__right-top .title')?.textContent || '').trim();
          const meta = (hit.querySelector('.list-item__right-bottom .bottom-left')?.textContent || '').trim();
          const wasSelected = hit.classList.contains('selected');
          const beforeHeader = (document.querySelector('.header-left')?.innerText || '').trim();
          const beforeUrl = location.href || '';
          hit.scrollIntoView({{ block: 'center' }});
          const r = hit.getBoundingClientRect();
          return {{
            found: true,
            num: targetNum,
            title,
            meta,
            wasSelected,
            changed: !wasSelected,
            origin: location.origin || '',
            beforeHeader,
            beforeUrl,
            rect: {{ x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height }},
          }};
        }})()
        """
        click_single_js = f"""
        (() => {{
          const targetNum = {int(session_num)};
          const items = Array.from(document.querySelectorAll('.course-list-wrapper .list-item'));
          const hit = items.find(el => parseInt((el.querySelector('.list-index .index')?.textContent || '').trim(), 10) === targetNum);
          if (!hit) return false;
          hit.scrollIntoView({{ block: 'center' }});
          hit.click();
          return true;
        }})()
        """
        info: dict[str, Any] = {}
        find_deadline = time.monotonic() + min(15.0, wait_seconds)
        while True:
            info = self.evaluate(probe_js, await_promise=False) or {}
            if info.get("found"):
                break
            if time.monotonic() >= find_deadline:
                raise ValueError(f"Session {session_num:02d} not found in HDU 节次 list.")
            time.sleep(0.5)

        is_hdu = "course.hdu.edu.cn" in str(info.get("origin") or "")
        before_header = str(info.get("beforeHeader") or "")
        before_url = str(info.get("beforeUrl") or "")
        was_selected = bool(info.get("wasSelected"))

        if not was_selected:
            if is_hdu:
                r0 = info.get("rect") or {}
                if float(r0.get("w", 0) or 0) > 0 and float(r0.get("h", 0) or 0) > 0:
                    try:
                        self.send("Page.bringToFront")
                    except Exception:
                        pass
                    time.sleep(0.15)
                    self.click_xy(float(r0["x"]), float(r0["y"]))
                else:
                    self.evaluate(click_single_js, await_promise=False)
            else:
                self.evaluate(click_single_js, await_promise=False)
            time.sleep(1.5)

        start = time.monotonic()
        retry_after = min(5.0, wait_seconds / 3.0)
        deadline = start + wait_seconds
        retried = False
        duration = 0.0
        switched_ok = False
        last_chk: dict[str, Any] = {}
        while True:
            chk = self.evaluate(
                f"""(() => {{
                  const items = Array.from(document.querySelectorAll('.course-list-wrapper .list-item'));
                  const hit = items.find(el => parseInt((el.querySelector('.list-index .index')?.textContent || '').trim(), 10) === {int(session_num)});
                  const selected = Boolean(hit && hit.classList.contains('selected'));
                  const header = (document.querySelector('.header-left')?.innerText || '').trim();
                  const url = location.href || '';
                  const vids = Array.from(document.querySelectorAll('video')).map(v => ({{
                    readyState: v.readyState || 0,
                    networkState: v.networkState || 0,
                    errorCode: v.error ? v.error.code : null,
                    duration: Number.isFinite(v.duration) ? v.duration : 0,
                  }}));
                  const emptyEl = document.querySelector('.el-empty, .empty, .no-data, .video-empty');
                  const bodyTxt = (document.body?.innerText || '');
                  const noVodMatch = bodyTxt.match(/暂无回放|暂无视频|暂未上传|未生成回放/);
                  const emptyHint = emptyEl ? (emptyEl.innerText || '').trim().slice(0, 80) : (noVodMatch ? noVodMatch[0] : '');
                  return {{ selected, header, url, vids, emptyHint }};
                }})()""",
                await_promise=False,
            ) or {}
            last_chk = chk
            selected = bool(chk.get("selected"))
            header = str(chk.get("header") or "")
            url = str(chk.get("url") or "")
            vids = chk.get("vids", [])
            ready = [v for v in vids if v.get("readyState", 0) >= 2 and v.get("duration", 0) > 0]
            ctx_changed = (
                was_selected
                or (not is_hdu)
                or (not before_header)
                or (header != before_header)
                or (url != before_url)
            )
            if selected and ctx_changed:
                if ready:
                    duration = max(float(v["duration"]) for v in ready)
                    switched_ok = True
                    break
                if not is_hdu:
                    switched_ok = True
                    break

            if time.monotonic() >= deadline:
                break

            if (not retried) and (not was_selected) and (not (selected and ctx_changed)) and (time.monotonic() - start >= retry_after):
                retried = True
                try:
                    self.send("Page.bringToFront")
                except Exception:
                    pass
                retry_probe = self.evaluate(probe_js, await_promise=False) or {}
                r_info = retry_probe.get("rect") or {}
                if float(r_info.get("w", 0) or 0) > 0 and float(r_info.get("h", 0) or 0) > 0:
                    self.click_xy(float(r_info["x"]), float(r_info["y"]))
                else:
                    self.evaluate(click_single_js, await_promise=False)
                time.sleep(0.8)
            time.sleep(0.35)

        if is_hdu and (not switched_ok or duration <= 0):
            raise RuntimeError(
                f"Failed to switch to session {session_num:02d} within {wait_seconds:.1f}s "
                f"(selected={last_chk.get('selected')}, duration={duration:.2f}, "
                f"vids={last_chk.get('vids')}, emptyHint={last_chk.get('emptyHint')!r}, "
                f"before_header={before_header!r}, after_header={last_chk.get('header')!r})."
            )
        if (not is_hdu) and (not switched_ok):
            raise RuntimeError(
                f"Failed to select mock session {session_num:02d} within {wait_seconds:.1f}s "
                f"(selected={last_chk.get('selected')})."
            )

        info["duration"] = round(duration, 2)
        info["afterHeader"] = str(last_chk.get("header") or "")
        info["retried"] = retried
        info.pop("rect", None)
        return info

    def install_silent_pause_hook(self) -> dict[str, Any]:
        """Keep all media elements muted and paused without touching virtual audio sinks."""
        hook_js = """
        (() => {
          if (window.__hduSilentPauseHooked) {
            document.querySelectorAll('video,audio').forEach(el => {
              try { el.muted = true; el.volume = 0; if (!el.paused) el.pause(); } catch (_e) {}
            });
            return { ok: true, alreadyInstalled: true };
          }
          window.__hduSilentPauseHooked = true;
          const silence = (el) => {
            try { el.muted = true; el.volume = 0; el.autoplay = false; } catch (_e) {}
            try { if (!el.paused) el.pause(); } catch (_e) {}
          };
          const origPlay = HTMLMediaElement.prototype.play;
          HTMLMediaElement.prototype.play = function() {
            silence(this);
            return Promise.resolve();
          };
          document.querySelectorAll('video,audio').forEach(silence);
          const startMo = () => {
            const root = document.documentElement || document;
            const mo = new MutationObserver(muts => {
              for (const m of muts) {
                for (const n of m.addedNodes) {
                  if (!n || n.nodeType !== 1) continue;
                  if (n.matches && n.matches('video,audio')) silence(n);
                  if (n.querySelectorAll) n.querySelectorAll('video,audio').forEach(silence);
                }
              }
            });
            mo.observe(root, { childList: true, subtree: true });
          };
          if (document.documentElement) startMo();
          else document.addEventListener('DOMContentLoaded', startMo, { once: true });
          return { ok: true, alreadyInstalled: false, hookedPlay: typeof origPlay === 'function' };
        })();
        """
        self.send("Page.addScriptToEvaluateOnNewDocument", {"source": hook_js})
        return self.evaluate(hook_js, await_promise=False) or {}

    def get_media_sources(self) -> dict[str, Any]:
        """Inspect `<video>` elements and return their current media source info in memory."""
        js = """
        (() => {
          const vids = Array.from(document.querySelectorAll('video')).map((v, idx) => {
            const src = v.currentSrc || v.src || '';
            const low = src.toLowerCase();
            const r = v.getBoundingClientRect();
            return {
              index: idx,
              id: v.id || '',
              src,
              videoWidth: v.videoWidth || 0,
              videoHeight: v.videoHeight || 0,
              duration: Number.isFinite(v.duration) ? v.duration : 0,
              readyState: v.readyState || 0,
              networkState: v.networkState || 0,
              rectCss: { x: r.left, y: r.top, w: r.width, h: r.height },
              isBlob: low.startsWith('blob:'),
              isHls: low.includes('.m3u8'),
            };
          });
          return {
            url: location.href || '',
            origin: location.origin || '',
            userAgent: navigator.userAgent || '',
            header: (document.querySelector('.header-left')?.innerText || '').trim(),
            videos: vids,
          };
        })()
        """
        return self.evaluate(js, await_promise=False) or {}

    def get_cookies_for_url(self, url: str) -> str:
        """Read cookies scoped strictly to a single URL (never leaks across origins)."""
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return ""
        try:
            res = self.send("Network.getCookies", {"urls": [url]})
            cookies = res.get("cookies") or []
            if cookies:
                return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))
        except Exception:
            pass
        # Only fall back to document.cookie if URL shares exact origin with current page
        try:
            target_p = urllib.parse.urlparse(url)
            target_origin = f"{target_p.scheme}://{target_p.netloc}".lower()
            page_origin = str(self.evaluate("location.origin || ''", await_promise=False) or "").lower()
            if page_origin and target_origin == page_origin:
                return str(self.evaluate("document.cookie || ''", await_promise=False) or "")
        except Exception:
            pass
        return ""

    def get_cookie_header(self, urls: list[str]) -> str:
        """Deprecated multi-URL helper; prefer `get_cookies_for_url` for origin isolation."""
        clean_urls = [str(u) for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))]
        if not clean_urls:
            return ""
        if len(clean_urls) == 1:
            return self.get_cookies_for_url(clean_urls[0])
        # Refuse to concatenate cookies across distinct origins
        origins = {
            (urllib.parse.urlparse(u).scheme, urllib.parse.urlparse(u).netloc.lower())
            for u in clean_urls
        }
        if len(origins) > 1:
            return ""
        return self.get_cookies_for_url(clean_urls[0])

    def __enter__(self) -> CDPClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            try:
                self._sock.close()
            except Exception:
                pass
