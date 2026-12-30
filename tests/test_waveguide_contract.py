"""Offline acceptance checks for hdu-lecture-notes. Run from the repository root.

Intentionally red on v3.1. No real classroom network traffic or credentials.
"""
import io
import shutil
import sys
import tempfile
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if not (ROOT / "tests/test_v30_mp4_ingest.py").is_file():
    ROOT = Path.cwd()
if not (ROOT / "tests/test_v30_mp4_ingest.py").is_file():
    raise SystemExit("Run from the hdu-lecture-notes root.")
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PIL import ImageDraw
import test_v30_mp4_ingest as fixtures
from core import mp4_sparse as sparse
from core.audit import audit_course
from core.capture_state import is_session_completed
from core.timeline import build_timeline, load_session_manifest


class _FullBody:
    status = 200
    headers = {"Content-Length": "1048576000", "Content-Type": "video/mp4"}

    def __init__(self):
        self.reads = 0

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def close(self):
        pass

    def read(self, *args, **kwargs):
        self.reads += 1
        raise RuntimeError("200 response body was consumed")


class RangeContract(unittest.TestCase):
    def test_ignore_range_without_reading_the_whole_file(self):
        response = _FullBody()
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaises((sparse.SparseUnsupportedError, RuntimeError)):
                sparse.fetch_mp4_moov("http://127.0.0.1/fixture.mp4", {}, 1048576000)
        self.assertEqual(response.reads, 0, "Check status before body.read()")


class LessonContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="hdu-contract-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        # IDR every 2 seconds. Short insert at 14..16s, red ink at 8..10s.
        for i in range(12):
            n = 1 if i < 5 else (2 if i == 7 else 3)
            im = fixtures._make_ppt_frame(1 if n == 2 else 2, red_pen=i == 4)
            ImageDraw.Draw(im).rectangle((220*n, 745, 220*n+210, 923), fill="#123579")
            im.save(cls.root / f"page{i:02d}.png")
        fixtures._make_teacher_frame().save(cls.root / "board.png")
        base = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "2"]
        opts = ["-pix_fmt", "yuv420p", "-threads", "2", "-c:v", "libx264",
                "-preset", "ultrafast", "-g", "50", "-sc_threshold", "0",
                "-c:a", "aac", "-b:a", "64k", "-t", "24", "-movflags", "+faststart"]
        subprocess.run(base + ["-framerate", "1/2", "-i", "page%02d.png", "-f", "lavfi",
                       "-i", "anullsrc=r=44100:cl=mono", "-vf", "fps=25"] + opts + ["ppt.mp4"],
                       cwd=cls.root, check=True, timeout=60)
        for duration in (12, 24):
            subprocess.run(base + ["-loop", "1", "-framerate", "25", "-i", "board.png",
                           "-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=44100:duration={duration}"]
                           + opts + [f"teacher{duration}.mp4"], cwd=cls.root, check=True, timeout=60)
        files = {p.name: p.read_bytes() for p in cls.root.glob("*.mp4")}
        server = fixtures.V30Mp4IngestTests()._start_multipart_server(files)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.base_url = f"http://127.0.0.1:{server.server_address[1]}/"

    def ingest(self, audio_seconds):
        course = f"Fixture{audio_seconds}"
        session = self.root / course / "S01"
        urls = [self.base_url + n for n in ("ppt.mp4", f"teacher{audio_seconds}.mp4")]
        with redirect_stdout(io.StringIO()):
            m = sparse.ingest_sparse_streams(
                course=course, session_name="S01", session_dir=session,
                stream_urls=urls, headers={}, audio_source="teacher", workers=2,
                ppt_interval_s=6.0, max_bb_frames=6)
        return session, m

    def test_short_audio_must_not_pass_or_be_skipped(self):
        folder, m = self.ingest(12)
        tl = build_timeline(m)
        report = audit_course(folder.parent, self.root / "audit", deep_audio=True)
        with self.subTest("verdict"):
            self.assertNotEqual(m["capture_status"], "complete")
        with self.subTest("source duration"):
            self.assertAlmostEqual(tl["duration"], 24, delta=.2)
        with self.subTest("audio coverage"):
            self.assertLess(tl["coverage"].get("audio_coverage_ratio", tl["coverage"]["coverage_ratio"]), .55)
        with self.subTest("resume"):
            self.assertFalse(is_session_completed(folder))
        with self.subTest("audit"):
            self.assertEqual(report["status_counts"].get("complete", 0), 0)

    def test_short_insert_and_final_ink(self):
        _, m = self.ingest(24)
        self.assertEqual(m["capture_status"], "complete")
        slides = m["slides"]
        with self.subTest("short insert"):
            self.assertTrue(any(13.95 <= p["t_start"] < 16 for p in slides),
                            "The 14..16s insert has its own IDR and was missed")
        with self.subTest("red ink"):
            self.assertTrue(any(p["has_annotations"] and p["t_start"] < 10 for p in slides),
                            "Red annotation immediately before the first transition was missed")

    def test_audit_versioned_audio_cache(self):
        source, _ = self.ingest(24)
        folder = self.root / "CacheCheck" / "S01"
        shutil.copytree(source, folder)
        report = self.root / "cache-audit"
        before = audit_course(folder.parent, report, deep_audio=True)
        self.assertEqual(before["status_counts"].get("complete"), 1)
        _, path, _ = load_session_manifest(folder)
        audio = (path.parent / "audio.mp3").resolve()
        self.assertTrue(audio.is_relative_to(folder.resolve()))
        with audio.open("r+b") as tmp_audio:
            tmp_audio.truncate(300)
        warm = audit_course(folder.parent, report, deep_audio=True)
        cold = audit_course(folder.parent, self.root / "cold", deep_audio=True)
        self.assertEqual(cold["status_counts"].get("failed"), 1)
        self.assertEqual(warm["status_counts"], cold["status_counts"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
