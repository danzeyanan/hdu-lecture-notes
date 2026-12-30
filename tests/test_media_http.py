"""Check media redirects using local HTTP servers only."""

import threading
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from core.video_ingest import download_media_file


class MediaRedirectTests(unittest.TestCase):
    def test_full_download_preserves_same_origin_only(self):
        seen = []
        sensitive = ("Cookie", "Authorization", "Proxy-Authorization")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, [h for h in sensitive if h in self.headers]))
                if self.path == "/end":
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"data")
                    return
                self.send_response(302)
                self.send_header("Location", "/same" if self.path == "/start" else target + "/end")
                self.end_headers()

        with ExitStack() as stack:
            def serve():
                server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(server.shutdown)
                return f"http://127.0.0.1:{server.server_port}"

            origin, target = serve(), serve()
            dest = Path(stack.enter_context(TemporaryDirectory())) / "sample.mp4"
            download_media_file(origin + "/start", dest, headers=dict.fromkeys(sensitive, "fixture"),
                                max_retries=0, timeout=5)
            self.assertEqual(dest.read_bytes(), b"data")
            self.assertEqual(seen, [("/start", list(sensitive)), ("/same", list(sensitive)), ("/end", [])])
