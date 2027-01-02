"""Sparse HTTP multipart/byteranges MP4 unpacker.

Reads MP4 indexes and probes, then extracts:
  - The MP4 `moov` index table (~1-3 MiB) with `elst`, `ctts`, and `stts` display timing
  - AAC samples streamed to FFmpeg with bounded in-flight requests
  - Sampled native-resolution H.264 IDR keyframes + low-budget adaptive refinement

Hardening:
  - Pre-read status & Content-Length validation (0 body reads on unexpected 200 / oversize)
  - RFC 9110 §15.3.7.2 merged/out-of-order multipart/byteranges slicer, missing-span-only retry
  - Thread-local persistent HTTP/1.1 keep-alive connection pool (safe fallback if unsupported)
  - Cross-origin redirect stripping for Cookie/Authorization; 401/403 stop; 429 Retry-After
"""

from __future__ import annotations

import bisect
import collections
import http.client
import re
import statistics
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

from core.audit import probe_audio_fast
from core.capture_state import VersionedRunStore, evaluate_capture_status
from core.media_http import _origin_tuple, _SafeRedirectHandler, _strip_sensitive_cross_origin
from core.video_ingest import (
    DEFAULT_AUDIO_BITRATE,
    _build_exact_sync_points,
    _mp3_sample_rate,
    _parse_content_range_total,
    _parse_db_value,
    _parse_silence_spans,
    _rebuild_sheets,
    _relpath_str,
    _require_tool,
    _score_ppt_frame,
)

# Capture original urlopen so unit tests patching urllib.request.urlopen bypass keep-alive pool
_ORIG_URLOPEN = urllib.request.urlopen


class SparseUnsupportedError(RuntimeError):
    """Raised when a remote MP4 or server cannot use sparse multipart/byteranges unpacking."""


HTTP_STAGE_KEYS = (
    "moov",
    "role_probe",
    "audio_probe",
    "audio",
    "ppt_coarse",
    "ppt_refine",
    "blackboard_probe",
    "blackboard",
    "retry",
    "failed",
)


def _label_to_stage(label: str) -> str:
    low = str(label or "").strip().lower()
    if low == "ppt":
        return "ppt_coarse"
    if low in HTTP_STAGE_KEYS:
        return low
    if "refine" in low:
        return "ppt_refine"
    if "role" in low:
        return "role_probe"
    if "audio_probe" in low:
        return "audio_probe"
    if "audio" in low:
        return "audio"
    if "blackboard_probe" in low or "bb_probe" in low:
        return "blackboard_probe"
    if "blackboard" in low or "bb" in low:
        return "blackboard"
    if "moov" in low:
        return "moov"
    return "other"


def _compute_stco_gap_buckets(chunks: list[dict[str, Any]]) -> dict[str, int]:
    """Histogram consecutive byte gaps between AAC chunks (stco interleaving telemetry)."""
    le_100 = 0
    b_101_512 = 0
    gt_512 = 0
    for i in range(len(chunks) - 1):
        gap = int(chunks[i + 1]["start"]) - int(chunks[i]["end"]) - 1
        if gap <= 100:
            le_100 += 1
        elif gap <= 512:
            b_101_512 += 1
        else:
            gt_512 += 1
    return {
        "le_100": le_100,
        "b_101_512": b_101_512,
        "gt_512": gt_512,
        "total_gaps": le_100 + b_101_512 + gt_512,
    }


class _HttpStats:
    """Thread-safe accumulator for HTTP response body accounting (excludes headers)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.ok_bytes = 0
        self.retry_bytes = 0
        self.failed_bytes = 0
        self.stages: dict[str, int] = {k: 0 for k in HTTP_STAGE_KEYS}

    def record(
        self,
        *,
        ok_bytes: int = 0,
        retry_bytes: int = 0,
        failed_bytes: int = 0,
        stage: str = "other",
    ) -> None:
        ob = int(ok_bytes)
        rb = int(retry_bytes)
        fb = int(failed_bytes)
        with self._lock:
            self.requests += 1
            self.ok_bytes += ob
            self.retry_bytes += rb
            self.failed_bytes += fb
            if ob:
                st = stage if stage in self.stages else stage
                self.stages[st] = self.stages.get(st, 0) + ob
            if rb:
                self.stages["retry"] += rb
            if fb:
                self.stages["failed"] += fb

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self.ok_bytes + self.retry_bytes + self.failed_bytes

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requests": self.requests,
                "ok_bytes": self.ok_bytes,
                "retry_bytes": self.retry_bytes,
                "failed_bytes": self.failed_bytes,
                "total_bytes": self.ok_bytes + self.retry_bytes + self.failed_bytes,
                "stages": dict(self.stages),
            }


class _KeepAlivePool:
    """Thread-local persistent HTTP/1.1 connection pool with safe close-on-error."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._all_conns: list[http.client.HTTPConnection] = []
        self._lock = threading.Lock()

    def _get_map(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        m = getattr(self._local, "conns", None)
        if m is None:
            m = {}
            self._local.conns = m
        return m

    def _get_or_open(self, origin: tuple[str, str, int], timeout: float) -> http.client.HTTPConnection:
        conns = self._get_map()
        conn = conns.get(origin)
        if conn is not None:
            return conn
        scheme, host, port = origin
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conns[origin] = conn
        with self._lock:
            self._all_conns.append(conn)
        return conn

    def _drop(self, origin: tuple[str, str, int]) -> None:
        conns = self._get_map()
        conn = conns.pop(origin, None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close_all(self) -> None:
        with self._lock:
            items = list(self._all_conns)
            self._all_conns.clear()
        for conn in items:
            try:
                conn.close()
            except OSError:
                pass

    def request_raw(
        self,
        url: str,
        method: str,
        headers: dict[str, str],
        timeout: float,
        *,
        expected_max_bytes: int | None = None,
        require_206: bool = True,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        cur_url = url
        cur_hdrs = {k: v for k, v in headers.items() if k.lower() != "connection"}
        cur_hdrs.setdefault("User-Agent", "Mozilla/5.0")
        cur_hdrs["Connection"] = "keep-alive"

        for _redir in range(6):
            p = urllib.parse.urlparse(cur_url)
            origin = _origin_tuple(cur_url)
            path = p.path or "/"
            if p.query:
                path += "?" + p.query

            # Retry once transparently if a stale pooled socket closes before replying
            last_conn_err: Exception | None = None
            for sock_try in range(2):
                conn = self._get_or_open(origin, timeout)
                conn.timeout = timeout
                try:
                    conn.request(method, path, headers=cur_hdrs)
                    resp = conn.getresponse()
                except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError, OSError) as exc:
                    self._drop(origin)
                    last_conn_err = exc
                    if sock_try == 0:
                        continue
                    raise

                status = int(resp.status)
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                ct = resp_hdrs.get("content-type", "")
                cl_raw = resp_hdrs.get("content-length")
                cl = int(cl_raw) if (cl_raw and cl_raw.isdigit()) else None

                # Redirect handling (drain empty redirect body if tiny, strip cross-origin creds)
                if status in (301, 302, 303, 307, 308):
                    loc = resp_hdrs.get("location")
                    if not loc:
                        self._drop(origin)
                        raise SparseUnsupportedError(f"Redirect {status} missing Location header")
                    try:
                        if cl is not None and cl <= 4096:
                            resp.read(cl)
                        else:
                            self._drop(origin)
                    except OSError:
                        self._drop(origin)
                    if resp.will_close:
                        self._drop(origin)
                    new_url = urllib.parse.urljoin(cur_url, loc)
                    cur_hdrs = _strip_sensitive_cross_origin(cur_hdrs, cur_url, new_url)
                    cur_hdrs["Connection"] = "keep-alive"
                    cur_url = new_url
                    break

                # HEAD returns no body
                if method.upper() == "HEAD":
                    try:
                        resp.close()
                    except OSError:
                        pass
                    if resp.will_close:
                        self._drop(origin)
                    return status, ct, b"", resp_hdrs

                # CRITICAL: check status & Content-Length BEFORE reading ANY bytes!
                if require_206 and status != 206:
                    self._drop(origin)
                    if status in (401, 403):
                        raise urllib.error.HTTPError(cur_url, status, resp.reason, resp.headers, None)
                    if status in (416, 429):
                        raise urllib.error.HTTPError(cur_url, status, resp.reason, resp.headers, None)
                    raise SparseUnsupportedError(f"Server did not honor byte-range request (status={status})")

                if expected_max_bytes is not None and cl is not None and cl > expected_max_bytes:
                    self._drop(origin)
                    raise SparseUnsupportedError(
                        f"Response Content-Length ({cl}) exceeds safety limit ({expected_max_bytes})"
                    )

                body = _read_bounded_body(resp, expected_len=cl, max_bytes=expected_max_bytes)
                if resp.will_close or (cl is not None and len(body) != cl):
                    self._drop(origin)
                return status, ct, body, resp_hdrs
            else:
                if last_conn_err is not None:
                    raise last_conn_err
        raise SparseUnsupportedError("Too many redirects")


def _read_bounded_body(
    resp,
    *,
    expected_len: int | None = None,
    max_bytes: int | None = None,
    chunk_size: int = 65536,
) -> bytes:
    """Read HTTP response body in bounded chunks, aborting immediately if limit exceeded."""
    chunks: list[bytes] = []
    got = 0
    while True:
        to_read = chunk_size
        if max_bytes is not None:
            rem = max_bytes - got
            if rem < 0:
                raise SparseUnsupportedError("Response body exceeded safety limit")
            to_read = min(chunk_size, rem + 1)
        data = resp.read(to_read)
        if not data:
            break
        got += len(data)
        if max_bytes is not None and got > max_bytes:
            try:
                resp.close()
            except OSError:
                pass
            raise SparseUnsupportedError(f"Response body exceeded safety limit ({max_bytes} bytes)")
        chunks.append(data)
    if expected_len is not None and got != expected_len:
        raise http.client.IncompleteRead(b"".join(chunks), expected_len - got)
    return b"".join(chunks)


def parse_boxes(buf: bytes, start: int = 0, end: int | None = None) -> list[tuple[str, int, int]]:
    """Return `(box_type, payload_start, box_end)` for ISO BMFF boxes within `buf[start:end]`."""
    limit = len(buf) if end is None else min(len(buf), int(end))
    pos = max(0, int(start))
    out: list[tuple[str, int, int]] = []
    while pos + 8 <= limit:
        size, raw_type = struct.unpack(">I4s", buf[pos : pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr or pos + size > limit:
            break
        btype = raw_type.decode("latin1", errors="replace")
        out.append((btype, pos + hdr, pos + size))
        pos += size
    return out


def _find_box(buf: bytes, start: int, end: int, name: str) -> tuple[int, int] | None:
    for btype, ps, pe in parse_boxes(buf, start, end):
        if btype == name:
            return (ps, pe)
    return None


def _read_descr_size(data: bytes, pos: int, end: int) -> tuple[int, int]:
    size = 0
    for _ in range(4):
        if pos >= end:
            break
        b = data[pos]
        pos += 1
        size = (size << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return size, pos


def _parse_esds_aac_config(esds_bytes: bytes) -> dict[str, int]:
    """Extract AAC AudioSpecificConfig fields from an MP4 `esds` fullbox payload."""
    pos = 4
    end = len(esds_bytes)
    while pos < end:
        tag = esds_bytes[pos]
        pos += 1
        size, pos = _read_descr_size(esds_bytes, pos, end)
        d_end = min(end, pos + size)
        if tag == 0x03:  # ES_Descriptor
            if pos + 3 > d_end:
                break
            flags = esds_bytes[pos + 2]
            pos += 3
            if flags & 0x80:
                pos += 2
            if flags & 0x40 and pos < d_end:
                url_len = esds_bytes[pos]
                pos += 1 + url_len
            if flags & 0x20:
                pos += 2
            continue
        if tag == 0x04:  # DecoderConfigDescriptor
            pos = min(d_end, pos + 13)
            continue
        if tag == 0x05:  # DecoderSpecificInfo (AudioSpecificConfig)
            asc = esds_bytes[pos:d_end]
            if len(asc) < 2:
                raise SparseUnsupportedError("AudioSpecificConfig too short in esds")
            b0, b1 = asc[0], asc[1]
            obj_type = (b0 >> 3) & 0x1F
            freq_idx = ((b0 & 0x07) << 1) | ((b1 >> 7) & 0x01)
            chan_cfg = (b1 >> 3) & 0x0F
            if obj_type == 31 and len(asc) >= 3:
                obj_type = 32 + (((b0 & 0x07) << 3) | ((b1 >> 5) & 0x07))
                freq_idx = (b1 >> 1) & 0x0F
                chan_cfg = ((b1 & 0x01) << 3) | ((asc[2] >> 5) & 0x07)
            if freq_idx == 15 or obj_type <= 0:
                raise SparseUnsupportedError(f"Unsupported AAC config (aot={obj_type}, freq_idx={freq_idx})")
            return {
                "audio_object_type": int(obj_type),
                "sampling_freq_index": int(freq_idx),
                "channel_config": int(chan_cfg or 1),
            }
        pos = d_end
    raise SparseUnsupportedError("Missing AudioSpecificConfig (tag 0x05) in esds")


def _parse_avcc(avcc_bytes: bytes) -> dict[str, Any]:
    """Parse an MP4 `avcC` box payload into NAL length size and SPS/PPS lists."""
    if len(avcc_bytes) < 7:
        raise SparseUnsupportedError("avcC box too short")
    nal_len_size = (avcc_bytes[4] & 0x03) + 1
    num_sps = avcc_bytes[5] & 0x1F
    pos = 6
    sps_list: list[bytes] = []
    for _ in range(num_sps):
        if pos + 2 > len(avcc_bytes):
            break
        sln = struct.unpack(">H", avcc_bytes[pos : pos + 2])[0]
        pos += 2
        if pos + sln > len(avcc_bytes):
            break
        sps_list.append(avcc_bytes[pos : pos + sln])
        pos += sln
    pps_list: list[bytes] = []
    if pos < len(avcc_bytes):
        num_pps = avcc_bytes[pos]
        pos += 1
        for _ in range(num_pps):
            if pos + 2 > len(avcc_bytes):
                break
            pln = struct.unpack(">H", avcc_bytes[pos : pos + 2])[0]
            pos += 2
            if pos + pln > len(avcc_bytes):
                break
            pps_list.append(avcc_bytes[pos : pos + pln])
            pos += pln
    if not sps_list or not pps_list:
        raise SparseUnsupportedError("avcC missing SPS or PPS")
    return {"nal_len_size": nal_len_size, "sps_list": sps_list, "pps_list": pps_list}


def wrap_aac_adts(
    sample: bytes,
    *,
    object_type: int,
    freq_idx: int,
    chan_cfg: int,
) -> bytes:
    """Wrap one raw AAC access unit with a 7-byte ADTS header."""
    profile = max(0, min(3, int(object_type) - 1))
    frame_len = len(sample) + 7
    hdr = bytearray(7)
    hdr[0] = 0xFF
    hdr[1] = 0xF1
    hdr[2] = ((profile & 0x03) << 6) | ((freq_idx & 0x0F) << 2) | ((chan_cfg >> 2) & 0x01)
    hdr[3] = ((chan_cfg & 0x03) << 6) | ((frame_len >> 11) & 0x03)
    hdr[4] = (frame_len >> 3) & 0xFF
    hdr[5] = ((frame_len & 0x07) << 5) | 0x1F
    hdr[6] = 0xFC
    return bytes(hdr) + sample


def avcc_sample_to_annexb(sample: bytes, avcc: dict[str, Any]) -> bytes:
    """Convert one AVCC length-prefixed H.264 IDR sample into Annex-B with SPS/PPS."""
    start_code = b"\x00\x00\x00\x01"
    nal_len_size = int(avcc["nal_len_size"])
    parts: list[bytes] = []
    for sps in avcc["sps_list"]:
        parts.append(start_code)
        parts.append(sps)
    for pps in avcc["pps_list"]:
        parts.append(start_code)
        parts.append(pps)

    pos = 0
    total = len(sample)
    while pos + nal_len_size <= total:
        nlen = int.from_bytes(sample[pos : pos + nal_len_size], byteorder="big")
        pos += nal_len_size
        if nlen <= 0 or pos + nlen > total:
            break
        parts.append(start_code)
        parts.append(sample[pos : pos + nlen])
        pos += nlen
    return b"".join(parts)


def _parse_edit_list(moov_bytes: bytes, ts: int, te: int, movie_timescale: int, track_timescale: int) -> tuple[float, list[dict[str, Any]]]:
    """Parse `edts -> elst` edit list returning `(leading_start_offset_s, entries)`."""
    edts = _find_box(moov_bytes, ts, te, "edts")
    if not edts:
        return 0.0, []
    elst = _find_box(moov_bytes, edts[0], edts[1], "elst")
    if not elst or (elst[1] - elst[0]) < 8:
        return 0.0, []
    ver = moov_bytes[elst[0]]
    count = struct.unpack(">I", moov_bytes[elst[0] + 4 : elst[0] + 8])[0]
    pos = elst[0] + 8
    entries: list[dict[str, Any]] = []
    for _ in range(count):
        if ver == 1:
            if pos + 20 > elst[1]:
                break
            seg_dur, media_time, rate_int, rate_frac = struct.unpack(">QqHH", moov_bytes[pos : pos + 20])
            pos += 20
        else:
            if pos + 12 > elst[1]:
                break
            seg_dur, media_time, rate_int, rate_frac = struct.unpack(">IiHH", moov_bytes[pos : pos + 12])
            pos += 12
        entries.append(
            {
                "segment_duration_s": round(seg_dur / float(movie_timescale or 1000), 3),
                "media_time": int(media_time),
                "media_rate": round(rate_int + rate_frac / 65536.0, 3),
            }
        )
    start_offset_s = 0.0
    if entries and entries[0]["media_time"] == -1:
        start_offset_s = float(entries[0]["segment_duration_s"])
    elif entries and entries[0]["media_time"] > 0:
        start_offset_s = -float(entries[0]["media_time"]) / float(track_timescale or 1000)
    return max(0.0, round(start_offset_s, 3)), entries


def parse_moov_tracks(moov_bytes: bytes) -> dict[str, Any]:
    """Parse video (H.264) & audio (AAC) sample/chunk tables with `elst` & `ctts` display timing."""
    movie_timescale = 1000
    mvhd = _find_box(moov_bytes, 0, len(moov_bytes), "mvhd")
    if mvhd and (mvhd[1] - mvhd[0]) >= 20:
        ver = moov_bytes[mvhd[0]]
        if ver == 1 and (mvhd[1] - mvhd[0]) >= 28:
            movie_timescale = struct.unpack(">I", moov_bytes[mvhd[0] + 20 : mvhd[0] + 24])[0] or 1000
        else:
            movie_timescale = struct.unpack(">I", moov_bytes[mvhd[0] + 12 : mvhd[0] + 16])[0] or 1000

    video_track: dict[str, Any] | None = None
    audio_track: dict[str, Any] | None = None
    max_dur = 0.0

    for btype, ts, te in parse_boxes(moov_bytes, 0, len(moov_bytes)):
        if btype != "trak":
            continue
        mdia = _find_box(moov_bytes, ts, te, "mdia")
        if not mdia:
            continue
        hdlr = _find_box(moov_bytes, mdia[0], mdia[1], "hdlr")
        if not hdlr or (hdlr[1] - hdlr[0]) < 12:
            continue
        handler = moov_bytes[hdlr[0] + 8 : hdlr[0] + 12].decode("latin1", errors="replace")
        if handler not in ("vide", "soun"):
            continue

        mdhd = _find_box(moov_bytes, mdia[0], mdia[1], "mdhd")
        timescale = 1000
        track_dur_s = 0.0
        if mdhd and (mdhd[1] - mdhd[0]) >= 20:
            ver = moov_bytes[mdhd[0]]
            if ver == 1 and (mdhd[1] - mdhd[0]) >= 32:
                timescale = struct.unpack(">I", moov_bytes[mdhd[0] + 20 : mdhd[0] + 24])[0] or 1000
                dur_ticks = struct.unpack(">Q", moov_bytes[mdhd[0] + 24 : mdhd[0] + 32])[0]
            else:
                timescale = struct.unpack(">I", moov_bytes[mdhd[0] + 12 : mdhd[0] + 16])[0] or 1000
                dur_ticks = struct.unpack(">I", moov_bytes[mdhd[0] + 16 : mdhd[0] + 20])[0]
            track_dur_s = dur_ticks / float(timescale)
            if track_dur_s > max_dur:
                max_dur = track_dur_s

        start_offset_s, edit_list = _parse_edit_list(moov_bytes, ts, te, movie_timescale, timescale)

        minf = _find_box(moov_bytes, mdia[0], mdia[1], "minf")
        if not minf:
            continue
        stbl = _find_box(moov_bytes, minf[0], minf[1], "stbl")
        if not stbl:
            continue

        stsd = _find_box(moov_bytes, stbl[0], stbl[1], "stsd")
        stsz = _find_box(moov_bytes, stbl[0], stbl[1], "stsz")
        stsc = _find_box(moov_bytes, stbl[0], stbl[1], "stsc")
        stco = _find_box(moov_bytes, stbl[0], stbl[1], "stco")
        co64 = _find_box(moov_bytes, stbl[0], stbl[1], "co64")
        stts = _find_box(moov_bytes, stbl[0], stbl[1], "stts")
        ctts = _find_box(moov_bytes, stbl[0], stbl[1], "ctts")
        stss = _find_box(moov_bytes, stbl[0], stbl[1], "stss")
        if not (stsd and stsz and stsc and (stco or co64)):
            continue

        const_sz, scnt = struct.unpack(">II", moov_bytes[stsz[0] + 4 : stsz[0] + 12])
        if const_sz > 0:
            sizes = [const_sz] * scnt
        else:
            if stsz[0] + 12 + 4 * scnt > stsz[1]:
                raise SparseUnsupportedError("Truncated stsz table")
            sizes = list(struct.unpack(f">{scnt}I", moov_bytes[stsz[0] + 12 : stsz[0] + 12 + 4 * scnt]))

        if stco:
            ccnt = struct.unpack(">I", moov_bytes[stco[0] + 4 : stco[0] + 8])[0]
            if stco[0] + 8 + 4 * ccnt > stco[1]:
                raise SparseUnsupportedError("Truncated stco table")
            offsets = list(struct.unpack(f">{ccnt}I", moov_bytes[stco[0] + 8 : stco[0] + 8 + 4 * ccnt]))
        else:
            assert co64 is not None
            ccnt = struct.unpack(">I", moov_bytes[co64[0] + 4 : co64[0] + 8])[0]
            if co64[0] + 8 + 8 * ccnt > co64[1]:
                raise SparseUnsupportedError("Truncated co64 table")
            offsets = list(struct.unpack(f">{ccnt}Q", moov_bytes[co64[0] + 8 : co64[0] + 8 + 8 * ccnt]))

        stsc_n = struct.unpack(">I", moov_bytes[stsc[0] + 4 : stsc[0] + 8])[0]
        stsc_rows = [
            struct.unpack(">III", moov_bytes[stsc[0] + 8 + 12 * i : stsc[0] + 20 + 12 * i])
            for i in range(stsc_n)
        ]

        # Decoding timestamps (stts)
        sample_dts: list[int] = []
        if stts and (stts[1] - stts[0]) >= 8:
            stts_n = struct.unpack(">I", moov_bytes[stts[0] + 4 : stts[0] + 8])[0]
            t_acc = 0
            for i in range(stts_n):
                if stts[0] + 8 + 8 * (i + 1) > stts[1]:
                    break
                cnt, delta = struct.unpack(">II", moov_bytes[stts[0] + 8 + 8 * i : stts[0] + 16 + 8 * i])
                for _ in range(cnt):
                    sample_dts.append(t_acc)
                    t_acc += delta

        # Composition offsets (ctts: v0 unsigned, v1 signed) for true display PTS
        sample_cto: list[int] = []
        if ctts and (ctts[1] - ctts[0]) >= 8:
            c_ver = moov_bytes[ctts[0]]
            ctts_n = struct.unpack(">I", moov_bytes[ctts[0] + 4 : ctts[0] + 8])[0]
            fmt_c = ">Ii" if c_ver == 1 else ">II"
            for i in range(ctts_n):
                if ctts[0] + 8 + 8 * (i + 1) > ctts[1]:
                    break
                cnt, off_val = struct.unpack(fmt_c, moov_bytes[ctts[0] + 8 + 8 * i : ctts[0] + 16 + 8 * i])
                for _ in range(cnt):
                    sample_cto.append(int(off_val))

        entries = parse_boxes(moov_bytes, stsd[0] + 8, stsd[1])
        if not entries:
            continue
        fmt_name, ent_s, ent_e = entries[0]

        if handler == "vide" and video_track is None:
            if fmt_name not in ("avc1", "avc3"):
                raise SparseUnsupportedError(f"Unsupported video codec box: {fmt_name}")
            if (ent_e - ent_s) < 78:
                continue
            width, height = struct.unpack(">HH", moov_bytes[ent_s + 24 : ent_s + 28])
            avcc_span = _find_box(moov_bytes, ent_s + 78, ent_e, "avcC")
            if not avcc_span:
                raise SparseUnsupportedError("H.264 track missing avcC box")
            avcc = _parse_avcc(moov_bytes[avcc_span[0] : avcc_span[1]])

            if stss and (stss[1] - stss[0]) >= 8:
                kcnt = struct.unpack(">I", moov_bytes[stss[0] + 4 : stss[0] + 8])[0]
                kf_set = set(
                    struct.unpack(f">{kcnt}I", moov_bytes[stss[0] + 8 : stss[0] + 8 + 4 * kcnt])
                )
            else:
                kf_set = set(range(1, scnt + 1))

            keyframes: list[dict[str, Any]] = []
            s_idx = 0
            for row_i, (first_c, spc, _) in enumerate(stsc_rows):
                next_c = stsc_rows[row_i + 1][0] if row_i + 1 < len(stsc_rows) else (ccnt + 1)
                for c1 in range(first_c, next_c):
                    if c1 - 1 >= len(offsets):
                        break
                    cur = offsets[c1 - 1]
                    for _ in range(spc):
                        if s_idx >= scnt:
                            break
                        sz = sizes[s_idx]
                        one_based = s_idx + 1
                        if one_based in kf_set:
                            if s_idx < len(sample_dts):
                                cto = sample_cto[s_idx] if s_idx < len(sample_cto) else 0
                                pts_s = max(0.0, (sample_dts[s_idx] + cto) / float(timescale) + start_offset_s)
                            else:
                                pts_s = track_dur_s * (s_idx / float(max(1, scnt))) + start_offset_s
                            keyframes.append(
                                {
                                    "sample_idx": one_based,
                                    "pts_s": round(pts_s, 3),
                                    "start": int(cur),
                                    "end": int(cur + sz - 1),
                                    "size": int(sz),
                                }
                            )
                        cur += sz
                        s_idx += 1

            keyframes.sort(key=lambda x: (float(x["pts_s"]), int(x["sample_idx"])))
            video_track = {
                "codec": "h264",
                "width": int(width),
                "height": int(height),
                "avcc": avcc,
                "duration_s": round(track_dur_s, 3),
                "start_offset_s": start_offset_s,
                "edit_list": edit_list,
                "has_ctts": bool(sample_cto),
                "sample_count": int(scnt),
                "expected_samples": int(scnt),
                "total_bytes": int(sum(sizes)),
                "keyframes": keyframes,
            }

        elif handler == "soun" and audio_track is None:
            if fmt_name != "mp4a":
                raise SparseUnsupportedError(f"Unsupported audio codec box: {fmt_name}")
            if (ent_e - ent_s) < 28:
                continue
            sub_start = ent_s + 28
            esds_span = _find_box(moov_bytes, sub_start, ent_e, "esds")
            if not esds_span:
                wave_span = _find_box(moov_bytes, sub_start, ent_e, "wave")
                if wave_span:
                    esds_span = _find_box(moov_bytes, wave_span[0], wave_span[1], "esds")
            if not esds_span:
                raise SparseUnsupportedError("AAC track missing esds box")
            aac_cfg = _parse_esds_aac_config(moov_bytes[esds_span[0] : esds_span[1]])

            chunks: list[dict[str, Any]] = []
            s_idx = 0
            for row_i, (first_c, spc, _) in enumerate(stsc_rows):
                next_c = stsc_rows[row_i + 1][0] if row_i + 1 < len(stsc_rows) else (ccnt + 1)
                for c1 in range(first_c, next_c):
                    if c1 - 1 >= len(offsets):
                        break
                    off = offsets[c1 - 1]
                    c_sizes: list[int] = []
                    if s_idx < len(sample_dts):
                        pts_start = max(0.0, sample_dts[s_idx] / float(timescale) + start_offset_s)
                    else:
                        pts_start = track_dur_s * (s_idx / float(max(1, scnt))) + start_offset_s
                    for _ in range(spc):
                        if s_idx >= scnt:
                            break
                        c_sizes.append(int(sizes[s_idx]))
                        s_idx += 1
                    total_c = sum(c_sizes)
                    if total_c > 0:
                        chunks.append(
                            {
                                "start": int(off),
                                "end": int(off + total_c - 1),
                                "pts_s": round(pts_start, 3),
                                "sample_sizes": c_sizes,
                            }
                        )

            audio_track = {
                "codec": "aac",
                "aac_cfg": aac_cfg,
                "duration_s": round(track_dur_s, 3),
                "start_offset_s": start_offset_s,
                "edit_list": edit_list,
                "sample_count": int(scnt),
                "expected_samples": int(scnt),
                "total_bytes": int(sum(sizes)),
                "chunks": chunks,
            }

    return {"video": video_track, "audio": audio_track, "duration_s": round(max_dur, 3)}


def _http_range_get(
    url: str,
    range_val: str,
    headers: dict[str, str],
    timeout: float,
    *,
    expected_max_bytes: int | None = None,
    require_206: bool = True,
    conn_pool: _KeepAlivePool | None = None,
) -> tuple[int, str, bytes, dict[str, str]]:
    """Perform an HTTP Range GET checking status & Content-Length BEFORE reading any body."""
    req_hdrs = dict(headers)
    req_hdrs.setdefault("User-Agent", "Mozilla/5.0")
    req_hdrs["Range"] = f"bytes={range_val}"

    # Use persistent keep-alive pool only when urlopen has NOT been monkeypatched by tests
    if conn_pool is not None and urllib.request.urlopen is _ORIG_URLOPEN:
        return conn_pool.request_raw(
            url,
            "GET",
            req_hdrs,
            timeout,
            expected_max_bytes=expected_max_bytes,
            require_206=require_206,
        )

    req = urllib.request.Request(url, headers=req_hdrs, method="GET")
    if urllib.request.urlopen is _ORIG_URLOPEN:
        opener = urllib.request.build_opener(_SafeRedirectHandler)
        resp_ctx = opener.open(req, timeout=timeout)
    else:
        resp_ctx = urllib.request.urlopen(req, timeout=timeout)

    with resp_ctx as resp:
        status = int(getattr(resp, "status", resp.getcode()))
        raw_hdrs = resp.headers or {}
        resp_hdrs = {str(k).lower(): str(v) for k, v in (raw_hdrs.items() if hasattr(raw_hdrs, "items") else [])}
        ct = resp_hdrs.get("content-type", "")
        cl_raw = resp_hdrs.get("content-length")
        cl = int(cl_raw) if (cl_raw and cl_raw.isdigit()) else None

        # CRITICAL: verify status & size BEFORE calling resp.read()!
        if require_206 and status != 206:
            try:
                resp.close()
            except OSError:
                pass
            raise SparseUnsupportedError(f"Server did not honor byte-range request (status={status})")
        if expected_max_bytes is not None and cl is not None and cl > expected_max_bytes:
            try:
                resp.close()
            except OSError:
                pass
            raise SparseUnsupportedError(
                f"Response Content-Length ({cl}) exceeds safety limit ({expected_max_bytes})"
            )

        body = _read_bounded_body(resp, expected_len=cl, max_bytes=expected_max_bytes)
        return status, ct, body, resp_hdrs


def head_content_length(
    url: str,
    headers: dict[str, str],
    timeout: float = 20.0,
    *,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> int:
    """Return remote file size via HEAD (falling back to Range: bytes=0-0)."""
    req_hdrs = dict(headers)
    req_hdrs.setdefault("User-Agent", "Mozilla/5.0")
    try:
        if conn_pool is not None and urllib.request.urlopen is _ORIG_URLOPEN:
            _, _, _, rh = conn_pool.request_raw(url, "HEAD", req_hdrs, timeout, require_206=False)
            cl = rh.get("content-length")
            if cl and cl.isdigit() and int(cl) > 0:
                return int(cl)
        else:
            req = urllib.request.Request(url, headers=req_hdrs, method="HEAD")
            opener = urllib.request.build_opener(_SafeRedirectHandler) if urllib.request.urlopen is _ORIG_URLOPEN else None
            ctx = opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)
            with ctx as resp:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > 0:
                    return int(cl)
    except (urllib.error.URLError, TimeoutError, OSError, SparseUnsupportedError):
        pass

    st, _, body, rh = _http_range_get(
        url, "0-0", req_hdrs, timeout, expected_max_bytes=16, require_206=True, conn_pool=conn_pool
    )
    if http_stats is not None:
        http_stats.record(ok_bytes=len(body), stage="moov")
    if st == 206 and len(body) <= 16:
        total = _parse_content_range_total(rh.get("content-range"))
        if total and total > 0:
            return int(total)
    raise SparseUnsupportedError("Unable to determine remote Content-Length")


def fetch_mp4_moov(
    url: str,
    headers: dict[str, str],
    total_bytes: int,
    timeout: float = 45.0,
    *,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> tuple[bytes, int]:
    """Fetch only the MP4 `moov` box payload using HTTP Range. Returns `(moov_payload, wire_bytes)`."""
    wire = 0
    probe_end = min(total_bytes - 1, 255)
    st, _, head, _ = _http_range_get(
        url,
        f"0-{probe_end}",
        headers,
        timeout,
        expected_max_bytes=(probe_end + 1) + 4096,
        require_206=True,
        conn_pool=conn_pool,
    )
    wire += len(head)
    if http_stats is not None:
        http_stats.record(ok_bytes=len(head), stage="moov")
    if st != 206:
        raise SparseUnsupportedError(f"Server did not honor byte-range request (status={st})")

    pos = 0
    moov_range: tuple[int, int] | None = None
    while pos + 8 <= len(head):
        sz, raw_type = struct.unpack(">I4s", head[pos : pos + 8])
        hdr = 8
        if sz == 1 and pos + 16 <= len(head):
            sz = struct.unpack(">Q", head[pos + 8 : pos + 16])[0]
            hdr = 16
        elif sz == 0:
            sz = total_bytes - pos
        btype = raw_type.decode("latin1", errors="replace")
        if btype == "moov":
            moov_range = (pos, min(total_bytes - 1, pos + sz - 1))
            break
        if sz < hdr:
            break
        pos += sz
        if pos >= len(head) and pos < total_bytes:
            moov_range = (pos, total_bytes - 1)
            break

    if moov_range is None:
        moov_range = (max(0, total_bytes - 4 * 1024 * 1024), total_bytes - 1)

    m_start, m_end = moov_range
    max_moov = 32 * 1024 * 1024
    expected_len = m_end - m_start + 1
    if expected_len > max_moov:
        raise SparseUnsupportedError(f"moov region unexpectedly large ({expected_len / 1048576:.1f} MiB)")

    st2, _, tail_buf, _ = _http_range_get(
        url,
        f"{m_start}-{m_end}",
        headers,
        timeout,
        expected_max_bytes=expected_len + 4096,
        require_206=True,
        conn_pool=conn_pool,
    )
    wire += len(tail_buf)
    if http_stats is not None:
        http_stats.record(ok_bytes=len(tail_buf), stage="moov")
    if st2 != 206:
        raise SparseUnsupportedError(f"Server did not honor moov range request (status={st2})")

    moov_span = _find_box(tail_buf, 0, len(tail_buf), "moov")
    if not moov_span:
        raise SparseUnsupportedError("moov box not found in fetched byte range")
    return tail_buf[moov_span[0] : moov_span[1]], wire


def _parse_multipart_segments(body: bytes, content_type: str) -> list[tuple[int, int, bytes, int | None]]:
    """Binary-safe RFC 9110 §15.3.7.2 multipart/byteranges parser returning `(start, end, data, total)`."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, flags=re.IGNORECASE)
    if not m:
        raise SparseUnsupportedError("multipart/byteranges missing boundary parameter")
    boundary = (m.group(1) or m.group(2)).encode("latin1")
    delim = b"--" + boundary

    segments: list[tuple[int, int, bytes, int | None]] = []
    pos = body.find(delim)
    while pos != -1:
        pos += len(delim)
        if body[pos : pos + 2] == b"--":
            break
        if body[pos : pos + 2] == b"\r\n":
            pos += 2
        elif body[pos : pos + 1] == b"\n":
            pos += 1
        hdr_end = body.find(b"\r\n\r\n", pos)
        sep_len = 4
        if hdr_end == -1:
            hdr_end = body.find(b"\n\n", pos)
            sep_len = 2
        if hdr_end == -1:
            break
        hdr_txt = body[pos:hdr_end].decode("latin1", errors="replace")
        data_start = hdr_end + sep_len
        cr_m = re.search(r"Content-Range:\s*bytes\s+(\d+)-(\d+)/(\d+|\*)", hdr_txt, flags=re.IGNORECASE)
        if not cr_m:
            pos = body.find(delim, data_start)
            continue
        s, e = int(cr_m.group(1)), int(cr_m.group(2))
        if e < s:
            raise SparseUnsupportedError(f"Invalid Content-Range in multipart response: {s}-{e}")
        total = int(cr_m.group(3)) if cr_m.group(3).isdigit() else None
        part_len = e - s + 1
        if data_start + part_len > len(body):
            raise http.client.IncompleteRead(body[data_start:], data_start + part_len - len(body))
        segments.append((s, e, body[data_start : data_start + part_len], total))
        pos = body.find(delim, data_start + part_len)
    return segments


def _extract_requested_spans(
    segments: list[tuple[int, int, bytes, int | None]],
    requested: list[tuple[int, int]],
) -> tuple[dict[tuple[int, int], bytes], list[tuple[int, int]]]:
    """Extract requested byte spans from merged/out-of-order segments; reject conflicting overlaps."""
    found: dict[tuple[int, int], bytes] = {}
    missing: list[tuple[int, int]] = []
    for rs, re_end in requested:
        matched_data: bytes | None = None
        for seg_s, seg_e, seg_data, _ in segments:
            if seg_s <= rs and seg_e >= re_end:
                off = rs - seg_s
                slice_b = seg_data[off : off + (re_end - rs + 1)]
                if matched_data is not None and matched_data != slice_b:
                    raise SparseUnsupportedError(f"Conflicting overlapping bytes for range {rs}-{re_end}")
                matched_data = slice_b
        if matched_data is not None:
            found[(rs, re_end)] = matched_data
        else:
            missing.append((rs, re_end))
    return found, missing


def _group_batches(spans: list[tuple[int, int]], batch_size: int) -> list[list[tuple[int, int]]]:
    batches: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    cur_len = 6
    for s, e in spans:
        tok = f"{s}-{e}"
        add_len = len(tok) + (1 if cur else 0)
        if cur and (len(cur) >= batch_size or cur_len + add_len > 7000):
            batches.append(cur)
            cur = [(s, e)]
            cur_len = 6 + len(tok)
        else:
            cur.append((s, e))
            cur_len += add_len
    if cur:
        batches.append(cur)
    return batches


def _fetch_single_batch(
    url: str,
    batch: list[tuple[int, int]],
    *,
    headers: dict[str, str],
    timeout: float,
    max_retries: int,
    label: str,
    conn_pool: _KeepAlivePool | None,
    http_stats: _HttpStats | None,
    cancel_event: threading.Event | None,
    version_state: dict[str, Any] | None,
    version_lock: threading.Lock | None,
    stage: str | None = None,
) -> tuple[list[bytes], int]:
    """Fetch one range batch, retrying ONLY missing spans and respecting 401/403/429."""
    eff_stage = stage or _label_to_stage(label)
    collected: dict[tuple[int, int], bytes] = {}
    pending = list(batch)
    wire_bytes = 0
    last_exc: Exception | None = None

    def _check_version(rh: dict[str, str], totals: list[int | None]) -> None:
        if version_state is None or version_lock is None:
            return
        etag = rh.get("etag")
        lm = rh.get("last-modified")
        tot = next((t for t in totals if t is not None), None)
        with version_lock:
            if etag:
                prev_e = version_state.get("etag")
                if prev_e and prev_e != etag:
                    raise SparseUnsupportedError("Remote object ETag changed mid-download")
                version_state["etag"] = etag
            elif lm:
                prev_l = version_state.get("last_modified")
                if prev_l and prev_l != lm:
                    raise SparseUnsupportedError("Remote object Last-Modified changed mid-download")
                version_state["last_modified"] = lm
            if tot is not None:
                prev_t = version_state.get("total")
                if prev_t is not None and prev_t != tot:
                    raise SparseUnsupportedError("Remote object size changed mid-download")
                version_state["total"] = tot

    for attempt in range(max_retries + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(f"Sparse batch cancelled for {label}")
        if not pending:
            break

        # Deduplicate pending spans while preserving order (compact ',' per RFC 9110 §14.1.2)
        uniq_pending = list(dict.fromkeys(pending))
        rng_val = ",".join(f"{s}-{e}" for s, e in uniq_pending)
        raw_expected = sum((e - s + 1) for s, e in uniq_pending)
        max_allowed = raw_expected + len(uniq_pending) * 256 + 4096

        try:
            status, ct, body, rh = _http_range_get(
                url,
                rng_val,
                headers,
                timeout,
                expected_max_bytes=max_allowed,
                require_206=True,
                conn_pool=conn_pool,
            )
            wire_bytes += len(body)
            if http_stats is not None:
                if attempt == 0:
                    http_stats.record(ok_bytes=len(body), stage=eff_stage)
                else:
                    http_stats.record(retry_bytes=len(body), stage="retry")

            if status != 206:
                raise SparseUnsupportedError(f"Expected HTTP 206 for {label} batch, got {status}")

            if "multipart/byteranges" in ct.lower():
                segments = _parse_multipart_segments(body, ct)
                _check_version(rh, [seg[3] for seg in segments])
                got_map, still_missing = _extract_requested_spans(segments, uniq_pending)
            else:
                # Single 206 response (covers single span OR server-merged contiguous span!)
                cr_hdr = rh.get("content-range", "")
                cr_m = re.search(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr_hdr, flags=re.IGNORECASE)
                if cr_m:
                    seg_s, seg_e = int(cr_m.group(1)), int(cr_m.group(2))
                    seg_tot = int(cr_m.group(3)) if cr_m.group(3).isdigit() else None
                    if seg_e - seg_s + 1 != len(body):
                        raise http.client.IncompleteRead(body, (seg_e - seg_s + 1) - len(body))
                    _check_version(rh, [seg_tot])
                    got_map, still_missing = _extract_requested_spans([(seg_s, seg_e, body, seg_tot)], uniq_pending)
                elif len(uniq_pending) == 1:
                    s0, e0 = uniq_pending[0]
                    if len(body) != (e0 - s0 + 1):
                        raise http.client.IncompleteRead(body, (e0 - s0 + 1) - len(body))
                    got_map, still_missing = {uniq_pending[0]: body}, []
                else:
                    raise SparseUnsupportedError(
                        f"Server does not support multipart/byteranges (Content-Type={ct[:40]})"
                    )

            collected.update(got_map)
            pending = still_missing
            if not pending:
                return [collected[sp] for sp in batch], wire_bytes
            raise http.client.IncompleteRead(b"", sum((e - s + 1) for s, e in pending))

        except SparseUnsupportedError:
            if cancel_event is not None:
                cancel_event.set()
            raise
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if http_stats is not None:
                http_stats.record(failed_bytes=0, stage="failed")
            if exc.code in (400, 401, 403, 404):
                if cancel_event is not None:
                    cancel_event.set()
                raise RuntimeError(f"Sparse download failed for {label}: HTTP {exc.code}") from exc
            if exc.code == 416:
                if cancel_event is not None:
                    cancel_event.set()
                raise SparseUnsupportedError(f"HTTP 416 Range Not Satisfiable for {label}") from exc
            if attempt >= max_retries:
                break
            sleep_s = min(8.0, float(2 ** attempt))
            if exc.code == 429 and exc.headers:
                ra = exc.headers.get("Retry-After")
                if ra and str(ra).strip().isdigit():
                    sleep_s = max(1.0, min(60.0, float(str(ra).strip())))
            time.sleep(sleep_s)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead) as exc:
            last_exc = exc
            if attempt >= max_retries:
                break
            time.sleep(min(8.0, float(2 ** attempt)))

    if cancel_event is not None:
        cancel_event.set()
    raise RuntimeError(f"Sparse batch failed for {label} after {max_retries + 1} attempts: {type(last_exc).__name__}")


def fetch_byte_ranges(
    url: str,
    spans: list[tuple[int, int]],
    *,
    headers: dict[str, str],
    batch_size: int = 250,
    workers: int = 2,
    timeout: float = 45.0,
    max_retries: int = 4,
    label: str = "sparse",
    stage: str | None = None,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> tuple[list[bytes], int]:
    """Fetch an ordered list of byte spans via concurrent HTTP multipart/byteranges."""
    if not spans:
        return [], 0

    eff_stage = stage or _label_to_stage(label)
    batches = _group_batches(spans, batch_size)
    cancel_event = threading.Event()
    version_state: dict[str, Any] = {}
    version_lock = threading.Lock()
    lock = threading.Lock()
    progress = {"done_spans": 0, "wire_bytes": 0, "last_log": time.monotonic()}
    total_spans = len(spans)
    start_wall = time.monotonic()

    def _run_batch(batch: list[tuple[int, int]]) -> tuple[list[bytes], int]:
        ordered, w_b = _fetch_single_batch(
            url,
            batch,
            headers=headers,
            timeout=timeout,
            max_retries=max_retries,
            label=label,
            stage=eff_stage,
            conn_pool=conn_pool,
            http_stats=http_stats,
            cancel_event=cancel_event,
            version_state=version_state,
            version_lock=version_lock,
        )
        with lock:
            progress["done_spans"] += len(batch)
            progress["wire_bytes"] += w_b
            now = time.monotonic()
            if (now - progress["last_log"]) >= 3.0:
                elapsed = max(0.001, now - start_wall)
                mb = progress["wire_bytes"] / 1048576.0
                print(
                    f"  [SPARSE] {label}: {progress['done_spans']}/{total_spans} chunks "
                    f"({mb:.2f} MiB, {mb / elapsed:.2f} MiB/s, {workers}c)",
                    flush=True,
                )
                progress["last_log"] = now
        return ordered, w_b

    if len(batches) == 1 or workers <= 1:
        results_by_batch = [_run_batch(b) for b in batches]
    else:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            results_by_batch = list(pool.map(_run_batch, batches))

    all_payloads: list[bytes] = []
    wire_total = 0
    for payload_list, w_bytes in results_by_batch:
        all_payloads.extend(payload_list)
        wire_total += w_bytes

    elapsed = max(0.001, time.monotonic() - start_wall)
    print(
        f"  [SPARSE] {label}: done {len(all_payloads)} chunks ({wire_total / 1048576.0:.2f} MiB "
        f"in {elapsed:.1f}s, {wire_total / 1048576.0 / elapsed:.2f} MiB/s)",
        flush=True,
    )
    return all_payloads, wire_total


def _chunks_to_adts_bytes(chunks: list[dict[str, Any]], payloads: list[bytes], aac_cfg: dict[str, int]) -> bytes:
    out: list[bytes] = []
    aot = aac_cfg["audio_object_type"]
    fi = aac_cfg["sampling_freq_index"]
    cc = aac_cfg["channel_config"]
    for ch, raw in zip(chunks, payloads):
        pos = 0
        for sz in ch["sample_sizes"]:
            sample = raw[pos : pos + sz]
            pos += sz
            if sample:
                out.append(wrap_aac_adts(sample, object_type=aot, freq_idx=fi, chan_cfg=cc))
    return b"".join(out)


def _pick_audio_window_chunks(
    chunks: list[dict[str, Any]],
    frac: float,
    window_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Select chunks spanning ~window_s seconds starting around fraction `frac`."""
    if not chunks:
        return []
    n = len(chunks)
    min_chunks = min(40, n)
    max_chunks = min(450, n)
    start_i = max(0, min(n - 1, int(n * frac)))
    t0 = float(chunks[start_i].get("pts_s") or 0.0)
    t_end = t0 + max(1.0, float(window_s))
    picked: list[dict[str, Any]] = []
    idx = start_i
    while idx < n and len(picked) < max_chunks:
        ch = chunks[idx]
        picked.append(ch)
        if len(picked) >= min_chunks and float(ch.get("pts_s") or 0.0) >= t_end:
            break
        idx += 1
    if len(picked) < min_chunks and start_i > 0:
        back_start = max(0, n - min_chunks)
        picked = chunks[back_start:]
    return picked


def probe_sparse_audio_loudness(
    url: str,
    audio_track: dict[str, Any],
    headers: dict[str, str],
    *,
    workers: int = 2,
    window_s: float = 10.0,
    check_all_three: bool = False,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> dict[str, Any]:
    """Fetch duration-based ~10s AAC slices via multi-range and measure volume in dB."""
    ffmpeg = _require_tool("ffmpeg")
    chunks = audio_track["chunks"]
    if not chunks:
        return {
            "mean_volume_db": -91.0,
            "max_volume_db": -91.0,
            "probe_means_db": [],
            "has_speech": False,
            "wire_bytes": 0,
        }

    wire_sum = 0
    probe_means: list[float] = []

    def _measure_at(frac: float) -> tuple[float, float]:
        nonlocal wire_sum
        picked = _pick_audio_window_chunks(chunks, frac, window_s=window_s)
        spans = [(c["start"], c["end"]) for c in picked]
        payloads, wire = fetch_byte_ranges(
            url,
            spans,
            headers=headers,
            batch_size=500,
            workers=workers,
            label="audio_probe",
            stage="audio_probe",
            conn_pool=conn_pool,
            http_stats=http_stats,
        )
        wire_sum += wire
        adts = _chunks_to_adts_bytes(picked, payloads, audio_track["aac_cfg"])
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-f", "aac", "-i", "pipe:0", "-af", "volumedetect", "-f", "null", "-"],
            input=adts,
            capture_output=True,
            timeout=30,
        )
        err = (proc.stderr or b"").decode("utf-8", errors="replace")
        m_db = _parse_db_value(err, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        x_db = _parse_db_value(err, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        probe_means.append(round(m_db, 2))
        return m_db, x_db

    mean_db, max_db = _measure_at(0.15)
    if len(chunks) > 80 and (check_all_three or mean_db <= -45.0):
        for frac in (0.50, 0.80):
            alt_mean, alt_max = _measure_at(frac)
            if alt_mean > mean_db:
                mean_db, max_db = alt_mean, alt_max

    return {
        "mean_volume_db": round(mean_db, 2),
        "max_volume_db": round(max_db, 2),
        "probe_means_db": probe_means,
        "has_speech": bool(mean_db > -65.0),
        "wire_bytes": int(wire_sum),
    }


def _read_exact_pipe(stream: Any, n_bytes: int) -> bytes:
    """Read exactly `n_bytes` from a binary stdout pipe (returns short bytes only on EOF)."""
    chunks: list[bytes] = []
    remaining = n_bytes
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def iter_decoded_annexb_keyframes(
    raw_samples: list[bytes],
    avcc: dict[str, Any],
    width: int,
    height: int,
    *,
    batch_size: int = 16,
    scale_size: tuple[int, int] | None = None,
    crop_box: tuple[int, int, int, int] | None = None,
) -> Iterator[tuple[int, Any]]:
    """Stream-decode H.264 IDR frames through ONE FFmpeg process with optional crop/scale.

    Falls back to single-frame decoding only for any tail frames missed on short read/error.
    """
    from PIL import Image

    del batch_size  # kept in signature for backward compatibility
    if not raw_samples:
        return
    ffmpeg = _require_tool("ffmpeg")
    src_w, src_h = int(width), int(height)

    vf_parts: list[str] = []
    eff_w, eff_h = src_w, src_h
    if crop_box is not None:
        cx1, cy1, cx2, cy2 = (int(v) for v in crop_box)
        cx1 = max(0, min(src_w - 2, cx1))
        cy1 = max(0, min(src_h - 2, cy1))
        cx2 = max(cx1 + 2, min(src_w, cx2))
        cy2 = max(cy1 + 2, min(src_h, cy2))
        cw, ch = cx2 - cx1, cy2 - cy1
        crop_box = (cx1, cy1, cx2, cy2)
        vf_parts.append(f"crop={cw}:{ch}:{cx1}:{cy1}")
        eff_w, eff_h = cw, ch

    if scale_size is not None:
        out_w, out_h = int(scale_size[0]), int(scale_size[1])
        vf_parts.append(f"scale={out_w}:{out_h}:flags=bilinear")
    else:
        out_w, out_h = eff_w, eff_h

    frame_bytes = out_w * out_h * 3

    def _decode_one(raw_s: bytes) -> Any:
        annexb = avcc_sample_to_annexb(raw_s, avcc)
        proc1 = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "h264",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            input=annexb,
            capture_output=True,
            timeout=30,
        )
        expected1 = src_w * src_h * 3
        if proc1.returncode != 0 or len(proc1.stdout) < expected1:
            raise SparseUnsupportedError("Failed to decode H.264 keyframe via FFmpeg")
        im = Image.frombytes("RGB", (src_w, src_h), proc1.stdout[:expected1])
        if crop_box is not None:
            im = im.crop(crop_box)
        if scale_size is not None and im.size != (out_w, out_h):
            im = im.resize((out_w, out_h), Image.Resampling.BILINEAR)
        return im

    cmd = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "h264",
        "-i",
        "pipe:0",
        "-fps_mode",
        "passthrough",
    ]
    if vf_parts:
        cmd.extend(["-vf", ",".join(vf_parts)])
    cmd.extend(["-f", "rawvideo", "-pix_fmt", "rgb24", "-"])

    yielded = 0
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stderr_chunks: list[bytes] = []

    def _writer() -> None:
        try:
            assert proc.stdin is not None
            for raw_s in raw_samples:
                proc.stdin.write(avcc_sample_to_annexb(raw_s, avcc))
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            ch = proc.stderr.read(4096)
            if not ch:
                break
            stderr_chunks.append(ch)

    w_thread = threading.Thread(target=_writer, daemon=True)
    e_thread = threading.Thread(target=_drain_stderr, daemon=True)
    w_thread.start()
    e_thread.start()

    aborted_early = False
    try:
        assert proc.stdout is not None
        while yielded < len(raw_samples):
            buf = _read_exact_pipe(proc.stdout, frame_bytes)
            if len(buf) < frame_bytes:
                break
            im = Image.frombytes("RGB", (out_w, out_h), buf)
            idx_out = yielded
            yielded += 1
            yield (idx_out, im)
    except GeneratorExit:
        aborted_early = True
        raise
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if (aborted_early or yielded < len(raw_samples)) and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=5.0)
        w_thread.join(timeout=5.0)
        e_thread.join(timeout=5.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if yielded < len(raw_samples):
        for k in range(yielded, len(raw_samples)):
            yield (k, _decode_one(raw_samples[k]))


def decode_annexb_keyframes(
    raw_samples: list[bytes],
    avcc: dict[str, Any],
    width: int,
    height: int,
    *,
    batch_size: int = 16,
) -> list[Any]:
    """Decode H.264 IDR keyframe samples to native-resolution PIL RGB Images."""
    return [img for _, img in iter_decoded_annexb_keyframes(raw_samples, avcc, width, height, batch_size=batch_size)]


def _is_black_frame_arr(arr: Any) -> bool:
    import numpy as np

    f = np.asarray(arr, dtype=np.float32)
    luma = 0.299 * f[:, :, 0] + 0.587 * f[:, :, 1] + 0.114 * f[:, :, 2]
    return bool(float(luma.mean()) < 12.0 and float(np.percentile(luma, 95.0)) < 25.0)


def _has_camera_chalkboard_roi(im: Any) -> bool:
    import numpy as np
    from PIL import Image

    from vision.blackboard import detect_blackboard_bbox
    from vision.slide_dedup import _rgb_max_min

    w, h = im.size
    fallback_box = (
        max(0, int(round(w * 0.42))),
        max(0, int(round(h * 0.09))),
        min(w, int(round(w * 0.98))),
        min(h, int(round(h * 0.88))),
    )
    bbox = detect_blackboard_bbox(im)
    if bbox == fallback_box or bbox[2] < int(round(w * 0.65)):
        return False
    crop_s = im.crop(bbox).convert("RGB").resize((160, 100), Image.Resampling.BILINEAR)
    carr = np.asarray(crop_s, dtype=np.float32)
    cr, cg, cb = carr[:, :, 0], carr[:, :, 1], carr[:, :, 2]
    cluma = 0.299 * cr + 0.587 * cg + 0.114 * cb
    cmx, cmn = _rgb_max_min(carr)
    cchroma = cmx - cmn
    dark_board_ratio = float(
        ((cluma >= 16.0) & (cluma <= 115.0) & ((cg - cr) >= -8.0) & ((cg - cb) >= -10.0) & (cchroma <= 65.0)).mean()
    )
    return dark_board_ratio >= 0.25


def probe_sparse_stream_role(
    url: str,
    video_track: dict[str, Any],
    headers: dict[str, str],
    *,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> dict[str, Any]:
    """Sample 3 keyframes via multi-range to classify PPT vs classroom/chalkboard."""
    import numpy as np

    from vision.slide_dedup import to_canonical_rgb

    kfs = video_track["keyframes"]
    if not kfs:
        return {
            "ppt_score": 0.0,
            "roles": [],
            "wire_bytes": 0,
            "is_all_black": False,
            "is_camera_like": False,
            "picked_indices": [],
            "thumbs": [],
        }
    picks = sorted({max(0, min(len(kfs) - 1, int(len(kfs) * frac))) for frac in (0.15, 0.45, 0.75)})
    spans = [(kfs[i]["start"], kfs[i]["end"]) for i in picks]
    payloads, wire = fetch_byte_ranges(
        url,
        spans,
        headers=headers,
        batch_size=3,
        workers=1,
        label="role_probe",
        stage="role_probe",
        conn_pool=conn_pool,
        http_stats=http_stats,
    )
    scores: list[float] = []
    roles: list[str] = []
    black_flags: list[bool] = []
    cam_flags: list[bool] = []
    thumbs: list[Any] = []
    for _, im in iter_decoded_annexb_keyframes(payloads, video_track["avcc"], video_track["width"], video_track["height"], batch_size=3):
        sc, role = _score_ppt_frame(im)
        scores.append(sc)
        roles.append(role)
        thumb_u8 = to_canonical_rgb(im).astype(np.uint8)
        thumbs.append(thumb_u8)
        black_flags.append(_is_black_frame_arr(thumb_u8))
        cam_flags.append(role != "direct_ppt" and _has_camera_chalkboard_roi(im))
    return {
        "ppt_score": round(float(statistics.median(scores)) if scores else 0.0, 3),
        "roles": roles,
        "wire_bytes": int(wire),
        "is_all_black": bool(black_flags) and all(black_flags),
        "is_camera_like": sum(1 for f in cam_flags if f) >= max(1, (len(cam_flags) + 1) // 2) and roles.count("direct_ppt") == 0,
        "picked_indices": picks,
        "thumbs": thumbs,
    }


def _prefer_teacher_audio(
    ppt: dict[str, Any], teacher: dict[str, Any], p_loud: dict[str, Any], t_loud: dict[str, Any],
    target_s: float,
) -> bool:
    """Prefer speech and material coverage shortfall before choosing smaller AAC bytes."""
    p_speech = bool(p_loud["has_speech"])
    t_speech = bool(t_loud["has_speech"])
    if p_speech != t_speech:
        return t_speech
    # When both tracks are silent, always pick smaller AAC payload (avoid noise-floor 48 kHz trap).
    if not p_speech and not t_speech:
        return int(teacher["total_bytes"]) < int(ppt["total_bytes"])

    def coverage(track: dict[str, Any]) -> float:
        start = float(track.get("start_offset_s") or 0)
        end = start + float(track["duration_s"])
        return max(0.0, min(target_s, end) - max(0.0, start))

    cov_p = coverage(ppt)
    cov_t = coverage(teacher)

    def _is_short(cov: float) -> bool:
        if target_s <= 0.0:
            return False
        ratio = cov / target_s
        return ratio < 0.90 or (ratio < 0.98 and (target_s - cov) > 15.0)

    short_p = _is_short(cov_p)
    short_t = _is_short(cov_t)
    if short_p != short_t:
        return short_p
    if abs(cov_t - cov_p) > 15.0:
        return cov_t > cov_p
    gain = float(t_loud["mean_volume_db"]) - float(p_loud["mean_volume_db"])
    if abs(gain) > 6.0:
        return gain > 0
    return int(teacher["total_bytes"]) < int(ppt["total_bytes"])


def extract_sparse_audio_to_mp3(
    url: str,
    audio_track: dict[str, Any],
    out_mp3_path: Path,
    *,
    headers: dict[str, str],
    bitrate: str = DEFAULT_AUDIO_BITRATE,
    workers: int = 2,
    batch_size: int = 500,
    max_duration_s: float = 0.0,
    start_time_s: float | None = None,
    end_time_s: float | None = None,
    source_role: str = "ppt",
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> tuple[dict[str, Any], int]:
    """Pipeline AAC multi-range download straight into ffmpeg stdin -> mono MP3 (zero temp AAC)."""
    ffmpeg = _require_tool("ffmpeg")
    sample_rate = _mp3_sample_rate(bitrate)
    mp3_path = Path(out_mp3_path).resolve()
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    all_chunks = audio_track["chunks"]
    expected_total_samples = int(audio_track.get("expected_samples") or sum(len(c["sample_sizes"]) for c in all_chunks))
    clip_limit_s = 0.0
    if start_time_s is not None and end_time_s is not None:
        t0 = max(0.0, float(start_time_s))
        t1 = max(t0, float(end_time_s))
        chunks = [c for c in all_chunks if (t0 - 0.5) <= float(c["pts_s"]) <= (t1 + 0.5)]
        expected_samples = sum(len(c["sample_sizes"]) for c in chunks)
        clip_limit_s = max(0.0, t1 - t0)
    elif max_duration_s and max_duration_s > 0.0:
        chunks = [c for c in all_chunks if float(c["pts_s"]) <= float(max_duration_s) + 0.5]
        expected_samples = sum(len(c["sample_sizes"]) for c in chunks)
        clip_limit_s = float(max_duration_s)
    else:
        chunks = all_chunks
        expected_samples = expected_total_samples

    spans = [(c["start"], c["end"]) for c in chunks]
    batches = _group_batches(spans, batch_size)
    chunk_groups: list[list[dict[str, Any]]] = []
    pos_c = 0
    for b in batches:
        chunk_groups.append(chunks[pos_c : pos_c + len(b)])
        pos_c += len(b)

    aot = audio_track["aac_cfg"]["audio_object_type"]
    fi = audio_track["aac_cfg"]["sampling_freq_index"]
    cc = audio_track["aac_cfg"]["channel_config"]

    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-y", "-f", "aac", "-i", "pipe:0"]
    if clip_limit_s > 0.0:
        cmd.extend(["-t", f"{clip_limit_s:.3f}"])
    cmd.extend(
        [
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-c:a",
            "libmp3lame",
            "-b:a",
            str(bitrate),
            "-compression_level",
            "5",
            "-af",
            "silencedetect=noise=-55dB:d=5,volumedetect",
            str(mp3_path),
        ]
    )

    cancel_event = threading.Event()
    version_state: dict[str, Any] = {}
    version_lock = threading.Lock()
    wire_total = 0
    received_samples = 0
    done_spans = 0
    start_wall = time.monotonic()
    last_log = start_wall
    stderr_chunks: list[bytes] = []
    completed_ok = False
    pipe_broken = False

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            ch = proc.stderr.read(4096)
            if not ch:
                break
            stderr_chunks.append(ch)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    def _fetch_group(b: list[tuple[int, int]]) -> tuple[list[bytes], int]:
        return _fetch_single_batch(
            url,
            b,
            headers=headers,
            timeout=45.0,
            max_retries=4,
            label="audio",
            stage="audio",
            conn_pool=conn_pool,
            http_stats=http_stats,
            cancel_event=cancel_event,
            version_state=version_state,
            version_lock=version_lock,
        )

    def _write_group(grp: list[dict[str, Any]], payloads: list[bytes], wb: int) -> None:
        nonlocal wire_total, done_spans, received_samples, pipe_broken, last_log
        wire_total += wb
        done_spans += len(grp)
        adts_parts: list[bytes] = []
        for ch, raw in zip(grp, payloads):
            p = 0
            for sz in ch["sample_sizes"]:
                sample = raw[p : p + sz]
                p += sz
                if sample:
                    adts_parts.append(wrap_aac_adts(sample, object_type=aot, freq_idx=fi, chan_cfg=cc))
                    received_samples += 1
        if adts_parts and not pipe_broken and proc.stdin is not None:
            try:
                proc.stdin.write(b"".join(adts_parts))
            except (BrokenPipeError, OSError):
                pipe_broken = True

        now = time.monotonic()
        if (now - last_log) >= 3.0:
            elapsed = max(0.001, now - start_wall)
            mb = wire_total / 1048576.0
            print(
                f"  [SPARSE] audio: {done_spans}/{len(chunks)} chunks "
                f"({mb:.2f} MiB, {mb / elapsed:.2f} MiB/s, {workers}c)",
                flush=True,
            )
            last_log = now

    try:
        max_in_flight = max(1, int(workers) * 2)
        if len(batches) <= 1 or workers <= 1:
            for b, grp in zip(batches, chunk_groups):
                payloads, wb = _fetch_group(b)
                _write_group(grp, payloads, wb)
        else:
            in_flight: collections.deque[tuple[list[dict[str, Any]], Any]] = collections.deque()
            next_i = 0
            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                while next_i < len(batches) and len(in_flight) < max_in_flight:
                    in_flight.append((chunk_groups[next_i], pool.submit(_fetch_group, batches[next_i])))
                    next_i += 1
                while in_flight:
                    grp, fut = in_flight.popleft()
                    payloads, wb = fut.result()
                    if next_i < len(batches):
                        in_flight.append((chunk_groups[next_i], pool.submit(_fetch_group, batches[next_i])))
                        next_i += 1
                    _write_group(grp, payloads, wb)

        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        rc = proc.wait(timeout=300)
        err_thread.join(timeout=10.0)
        stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        completed_ok = True

        elapsed_a = max(0.001, time.monotonic() - start_wall)
        print(
            f"  [SPARSE] audio: done {done_spans} chunks ({wire_total / 1048576.0:.2f} MiB "
            f"in {elapsed_a:.1f}s, {wire_total / 1048576.0 / elapsed_a:.2f} MiB/s)",
            flush=True,
        )

        silence_spans = _parse_silence_spans(stderr)
        mean_db = _parse_db_value(stderr, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        max_db = _parse_db_value(stderr, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        max_rms = 0.0 if max_db <= -90.0 else round(32767.0 * (10.0 ** (max_db / 20.0)), 2)

        file_bytes = mp3_path.stat().st_size if mp3_path.is_file() else 0
        probe = probe_audio_fast(mp3_path) if (rc == 0 and mp3_path.is_file()) else {}
        audio_sec = float(probe.get("duration_s") or 0.0)

        return (
            {
                "out_mp3_path": "audio.mp3",
                "audio_sec": round(audio_sec, 3),
                "source_audio_duration_s": round(float(audio_track.get("duration_s") or 0.0), 3),
                "audio_start_s": round(float(audio_track.get("start_offset_s") or 0.0), 3),
                "expected_samples": int(expected_samples),
                "received_samples": int(received_samples),
                "file_bytes": int(file_bytes),
                "sample_rate": int(probe.get("sample_rate") or sample_rate),
                "channels": 1,
                "bitrate": str(bitrate),
                "source_role": str(source_role),
                "max_volume_db": round(max_db, 2),
                "mean_volume_db": round(mean_db, 2),
                "max_rms": max_rms,
                "silence_alert": bool(max_rms < 20.0),
                "silence_spans": silence_spans,
                "dropped_sec": 0.0,
                "writer_error": None if rc == 0 else (stderr.strip()[:400] or f"ffmpeg_exit_{rc}"),
                "ffmpeg_returncode": int(rc),
                "drain_timeout": False,
            },
            int(wire_total),
        )
    finally:
        cancel_event.set()
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        err_thread.join(timeout=5.0)
        if proc.stderr is not None and not proc.stderr.closed:
            try:
                proc.stderr.close()
            except OSError:
                pass
        if not completed_ok and mp3_path.is_file():
            try:
                mp3_path.unlink(missing_ok=True)
            except OSError:
                pass


def _select_periodic_keyframes(
    keyframes: list[dict[str, Any]],
    interval_s: float,
    max_duration_s: float = 0.0,
) -> list[dict[str, Any]]:
    kfs = keyframes
    if max_duration_s and max_duration_s > 0.0:
        kfs = [k for k in kfs if float(k["pts_s"]) <= float(max_duration_s) + 0.5]
    if not kfs:
        return []
    step = max(0.5, float(interval_s))
    picked: list[dict[str, Any]] = [kfs[0]]
    last_pts = float(kfs[0]["pts_s"])
    for k in kfs[1:-1]:
        if (float(k["pts_s"]) - last_pts) >= step - 0.15:
            picked.append(k)
            last_pts = float(k["pts_s"])
    if len(kfs) > 1 and kfs[-1]["sample_idx"] != picked[-1]["sample_idx"]:
        picked.append(kfs[-1])
    return picked


def _plan_adaptive_refinement_kfs(
    all_kfs: list[dict[str, Any]],
    coarse_kfs: list[dict[str, Any]],
    coarse_thumbs: list[Any],
    *,
    max_refine_bytes: int,
    max_duration_s: float = 0.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select high-value intermediate keyframes within `max_refine_bytes`.

    Targets two cases missed by 6s coarse sampling:
      1. Transition boundaries (`flip` or `ink_update`): fetches up to 2 intermediate KFs right
         before the flip to capture pre-flip red ink (e.g., 8..10s before transition).
      2. Same-slide windows: fetches KFs with sharp `stsz` frame-size spikes (>= 25% vs neighbors)
         to catch brief A->B->A inserts (e.g., 14..16s insert).
    """
    from vision.slide_dedup import classify_pair, compute_slide_metrics

    pool_kfs = [k for k in all_kfs if (max_duration_s <= 0.0 or float(k["pts_s"]) <= max_duration_s + 0.5)]
    if len(coarse_kfs) < 2 or not pool_kfs or max_refine_bytes <= 0:
        return [], []

    already = {int(k["sample_idx"]) for k in coarse_kfs}
    idx_by_sample = {int(k["sample_idx"]): i for i, k in enumerate(pool_kfs)}

    candidates: dict[int, tuple[int, float, dict[str, Any]]] = {}  # sample_idx -> (priority, score, kf)
    blind_spots: list[dict[str, Any]] = []

    for i in range(len(coarse_kfs) - 1):
        k0, k1 = coarse_kfs[i], coarse_kfs[i + 1]
        p0 = idx_by_sample.get(int(k0["sample_idx"]))
        p1 = idx_by_sample.get(int(k1["sample_idx"]))
        if p0 is None or p1 is None or p1 <= p0 + 1:
            continue
        inter = [k for k in pool_kfs[p0 + 1 : p1] if int(k["sample_idx"]) not in already]
        if not inter:
            continue

        verdict = classify_pair(compute_slide_metrics(coarse_thumbs[i], coarse_thumbs[i + 1]))
        if verdict == "ink_update":
            last_mid = inter[-1]
            candidates[int(last_mid["sample_idx"])] = (1, 2.0, last_mid)
            if len(inter) >= 2:
                # Use (len - 1) // 2 so a 2-item gap [8s, 10s] picks 8s as well as 10s!
                mid_k = inter[(len(inter) - 1) // 2]
                if int(mid_k["sample_idx"]) not in candidates:
                    candidates[int(mid_k["sample_idx"])] = (1, 1.8, mid_k)
        elif verdict == "flip":
            sz0 = max(1.0, float(int(k0["size"])))
            sz1 = max(1.0, float(int(k1["size"])))
            small_clip = len(coarse_kfs) <= 20
            last_mid = inter[-1]
            last_sz = float(int(last_mid["size"]))
            last_delta = min(abs(last_sz - sz0) / sz0, abs(last_sz - sz1) / sz1)
            last_prio = 1 if (small_clip or last_delta >= 0.08) else 2
            last_score = (1.0 if last_prio == 1 else 0.5) + last_delta
            candidates[int(last_mid["sample_idx"])] = (last_prio, last_score, last_mid)
            if len(inter) >= 2:
                mid_k = inter[(len(inter) - 1) // 2]
                mid_sz = float(int(mid_k["size"]))
                mid_delta = min(abs(mid_sz - sz0) / sz0, abs(mid_sz - sz1) / sz1)
                mid_prio = 1 if (small_clip or mid_delta >= 0.18) else 3
                mid_score = (0.9 if mid_prio == 1 else 0.2) + mid_delta
                if int(mid_k["sample_idx"]) not in candidates:
                    candidates[int(mid_k["sample_idx"])] = (mid_prio, mid_score, mid_k)
        else:
            # Same-slide window: check frame byte-size spikes for hidden A->B->A short inserts
            end_med = max(1.0, float(statistics.median([int(k0["size"]), int(k1["size"])])))
            for j, mk in enumerate(inter):
                sz = float(int(mk["size"]))
                prev_sz = float(int(pool_kfs[p0 + j]["size"])) if (p0 + j) >= 0 else end_med
                rel_spike = max(abs(sz - prev_sz) / max(1.0, prev_sz), abs(sz - end_med) / end_med)
                if rel_spike >= 0.25:
                    cur_entry = candidates.get(int(mk["sample_idx"]))
                    if cur_entry is None or rel_spike > cur_entry[1]:
                        candidates[int(mk["sample_idx"])] = (1 if rel_spike >= 0.45 else 2, rel_spike, mk)

    ordered = sorted(candidates.values(), key=lambda x: (x[0], -x[1], float(x[2]["pts_s"])))
    selected: list[dict[str, Any]] = []
    skipped_p1: list[float] = []
    used_bytes = 0
    for prio, score, kf in ordered:
        sz = int(kf["size"])
        if used_bytes + sz <= max_refine_bytes:
            selected.append(kf)
            used_bytes += sz
        elif prio == 1:
            skipped_p1.append(float(kf["pts_s"]))
    skipped_p1.sort()
    for ts in skipped_p1:
        if blind_spots and (ts - blind_spots[-1]["t_end"]) <= 12.0:
            blind_spots[-1]["t_end"] = round(ts, 2)
            blind_spots[-1]["count"] += 1
        else:
            blind_spots.append(
                {
                    "t_start": round(ts, 2),
                    "t_end": round(ts, 2),
                    "count": 1,
                    "reason": "refine_budget_exceeded",
                    "priority": 1,
                }
            )
    selected.sort(key=lambda x: (float(x["pts_s"]), int(x["sample_idx"])))
    return selected, blind_spots


def _select_blackboard_keyframes(
    keyframes: list[dict[str, Any]],
    ppt_flip_times: list[float],
    *,
    max_frames: int = 75,
    max_duration_s: float = 0.0,
) -> list[dict[str, Any]]:
    """Select sparse teacher keyframes aligned near PPT flips for temporal-median erasure."""
    kfs = keyframes
    if max_duration_s and max_duration_s > 0.0:
        kfs = [k for k in kfs if float(k["pts_s"]) <= float(max_duration_s) + 0.5]
    if not kfs or max_frames <= 0:
        return []

    target_times: list[float] = []
    for ft in ppt_flip_times:
        for delta in (-8.0, -4.0, 0.0):
            target_times.append(max(0.0, float(ft) + delta))
    end_t = float(kfs[-1]["pts_s"])
    t = 0.0
    while t <= end_t:
        target_times.append(t)
        t += 90.0
    target_times.append(end_t)

    selected_map: dict[int, dict[str, Any]] = {}
    pts_list = [float(k["pts_s"]) for k in kfs]
    for tt in sorted(target_times):
        idx = bisect.bisect_left(pts_list, tt)
        cand = []
        if idx < len(kfs):
            cand.append(kfs[idx])
        if idx > 0:
            cand.append(kfs[idx - 1])
        best = min(cand, key=lambda x: abs(float(x["pts_s"]) - tt))
        selected_map[int(best["sample_idx"])] = best

    ordered = sorted(selected_map.values(), key=lambda x: float(x["pts_s"]))
    if len(ordered) > max_frames:
        step = len(ordered) / float(max_frames)
        sampled = [ordered[min(len(ordered) - 1, int(i * step))] for i in range(max_frames)]
        seen: set[int] = set()
        deduped = []
        for k in sampled:
            if int(k["sample_idx"]) not in seen:
                seen.add(int(k["sample_idx"]))
                deduped.append(k)
        ordered = deduped
    return ordered


def extract_sparse_blackboard_from_url(
    url: str,
    headers: dict[str, str],
    bb_dir: Path,
    ppt_flip_times: list[float],
    *,
    max_bb_frames: int = 75,
    workers: int = 2,
    max_duration_s: float = 0.0,
) -> tuple[list[Any], int, dict[str, Any]]:
    """Fetch sparse teacher/chalkboard keyframes from a remote MP4 via moov + multipart Range."""
    from vision.blackboard import BlackboardTracker

    pool = _KeepAlivePool()
    http_stats = _HttpStats()
    try:
        total_bytes = head_content_length(url, headers, conn_pool=pool)
        moov_bytes, wire = fetch_mp4_moov(url, headers, total_bytes, conn_pool=pool, http_stats=http_stats)
        tracks = parse_moov_tracks(moov_bytes)
        vt = tracks.get("video")
        if not vt or not vt.get("keyframes"):
            return [], wire, {"total_bytes": total_bytes, "frames": 0}

        picked = _select_blackboard_keyframes(
            vt["keyframes"], ppt_flip_times, max_frames=max_bb_frames, max_duration_s=max_duration_s
        )
        if not picked:
            return [], wire, {"total_bytes": total_bytes, "frames": 0}

        spans = [(k["start"], k["end"]) for k in picked]
        payloads, w_kf = fetch_byte_ranges(
            url,
            spans,
            headers=headers,
            batch_size=15,
            workers=workers,
            label="blackboard",
            conn_pool=pool,
            http_stats=http_stats,
        )
        wire += w_kf

        tracker = BlackboardTracker(out_dir=bb_dir)
        flip_idx = 0
        sorted_flips = sorted(ppt_flip_times)
        for idx_f, im in iter_decoded_annexb_keyframes(payloads, vt["avcc"], vt["width"], vt["height"], batch_size=16):
            ts = float(picked[idx_f]["pts_s"])
            while flip_idx < len(sorted_flips) and ts >= sorted_flips[flip_idx]:
                tracker.flush_on_slide_flip()
                flip_idx += 1
            tracker.process_frame(im, lecture_ts=ts)
        records = tracker.finalize()
        meta = {
            "width": vt["width"],
            "height": vt["height"],
            "video_codec": vt["codec"],
            "duration_s": vt["duration_s"],
            "file_bytes": total_bytes,
            "frames_fetched": len(picked),
        }
        return records, wire, meta
    finally:
        pool.close_all()


def _headers_for_url(headers_arg: dict[str, str] | dict[str, dict[str, str]], url: str) -> dict[str, str]:
    """Support either flat header dict or per-URL header mapping (`{url: {...}}`)."""
    if url in headers_arg and isinstance(headers_arg[url], dict):
        return dict(headers_arg[url])  # type: ignore[arg-type]
    if any(isinstance(v, dict) for v in headers_arg.values()):
        return {"User-Agent": "Mozilla/5.0"}
    return dict(headers_arg)  # type: ignore[arg-type]


def ingest_sparse_streams(
    *,
    course: str,
    session_name: str,
    session_dir: Path,
    stream_urls: list[str],
    headers: dict[str, str] | dict[str, dict[str, str]],
    ppt_interval_s: float = 6.0,
    max_bb_frames: int = 75,
    audio_source: str = "auto",
    audio_bitrate: str = DEFAULT_AUDIO_BITRATE,
    trim_ppt_margins_flag: bool = False,
    no_blackboard: bool = False,
    max_lecture_minutes: float = 0.0,
    workers: int = 2,
    run_id: str | None = None,
    legacy_flat: bool = False,
    skip_empty_room: bool = True,
    time_range: tuple[float, float] | None = None,
    no_audio: bool = False,
    build_sheets: bool = True,
) -> dict[str, Any]:
    """Sparse dual/single remote MP4 ingestion with bounded RAM, streaming decode & adaptive refinement."""
    import numpy as np

    from vision.blackboard import BlackboardTracker
    from vision.slide_dedup import SlideDeduplicator, compute_slide_metrics, trim_ppt_margins

    if not stream_urls:
        raise ValueError("ingest_sparse_streams requires at least 1 stream URL")
    if time_range is not None and legacy_flat:
        # A standalone flat clip is supported, but it must not replace an existing recording.
        target = Path(session_dir)
        if any((target / name).exists() for name in ("manifest.json", "current.json", "audio.mp3", "slides", "blackboard")):
            raise ValueError("Use a fresh directory for a flat time-range clip")

    t_start_wall = time.monotonic()
    urls = list(stream_urls[:2])
    wire_bytes = 0
    original_total_bytes = 0
    http_stats = _HttpStats()
    conn_pool = _KeepAlivePool()

    try:
        # Step 1: Probe Content-Length and fetch ONLY moov tables (~2 MiB each)
        stream_entries: list[dict[str, Any]] = []
        for idx, u in enumerate(urls):
            uh = _headers_for_url(headers, u)
            sz = head_content_length(u, uh, conn_pool=conn_pool, http_stats=http_stats)
            original_total_bytes += sz
            moov, w_moov = fetch_mp4_moov(u, uh, sz, conn_pool=conn_pool, http_stats=http_stats)
            wire_bytes += w_moov
            parsed = parse_moov_tracks(moov)
            if not parsed.get("video"):
                raise SparseUnsupportedError(f"stream_{idx} has no H.264 video track")
            stream_entries.append(
                {
                    "idx": idx,
                    "url": u,
                    "headers": uh,
                    "total_bytes": sz,
                    "video": parsed["video"],
                    "audio": parsed["audio"],
                    "duration_s": float(parsed["duration_s"] or 0.0),
                }
            )
            print(
                f"[SPARSE] stream_{idx}: {parsed['video']['width']}x{parsed['video']['height']} "
                f"({sz / 1048576.0:.1f} MiB raw, moov={w_moov / 1048576.0:.2f} MiB, "
                f"kfs={len(parsed['video']['keyframes'])}, audio={'yes' if parsed['audio'] else 'no'}, "
                f"ctts={'yes' if parsed['video'].get('has_ctts') else 'no'})",
                flush=True,
            )

        # Step 2: Classify PPT vs teacher stream roles visually with camera role-swap guard
        role_by_idx: dict[int, dict[str, Any]] = {}
        if len(stream_entries) == 1:
            ppt_entry = stream_entries[0]
            teacher_entry = None
            layout_degraded: str | None = "single_video_only"
            role_info = probe_sparse_stream_role(
                ppt_entry["url"], ppt_entry["video"], ppt_entry["headers"], conn_pool=conn_pool, http_stats=http_stats
            )
            role_by_idx[ppt_entry["idx"]] = role_info
            wire_bytes += role_info["wire_bytes"]
            single_primary_role = max(set(role_info["roles"]), key=role_info["roles"].count) if role_info["roles"] else "direct_ppt"
        else:
            layout_degraded = None
            single_primary_role = "direct_ppt"
            max_px = max(e["video"]["width"] * e["video"]["height"] for e in stream_entries)
            min_px = min(e["video"]["width"] * e["video"]["height"] for e in stream_entries)
            scored: list[tuple[float, int, dict[str, Any], dict[str, Any]]] = []
            for e in stream_entries:
                ri = probe_sparse_stream_role(
                    e["url"], e["video"], e["headers"], conn_pool=conn_pool, http_stats=http_stats
                )
                role_by_idx[e["idx"]] = ri
                wire_bytes += ri["wire_bytes"]
                sc = float(ri["ppt_score"])
                px = e["video"]["width"] * e["video"]["height"]
                if min_px > 0 and max_px >= 1.5 * min_px and px == max_px:
                    sc += 0.35
                scored.append((sc, -e["total_bytes"], e, ri))

            e0, ri0 = scored[0][2], scored[0][3]
            e1, ri1 = scored[1][2], scored[1][3]
            dp0 = ri0["roles"].count("direct_ppt") > len(ri0["roles"]) / 2.0 if ri0["roles"] else False
            dp1 = ri1["roles"].count("direct_ppt") > len(ri1["roles"]) / 2.0 if ri1["roles"] else False
            same_res = (
                e0["video"]["width"] == e1["video"]["width"]
                and e0["video"]["height"] == e1["video"]["height"]
            )
            if dp0 != dp1:
                ppt_entry, teacher_entry = (e0, e1) if dp0 else (e1, e0)
            elif (
                ri0["is_camera_like"]
                and (not ri1["is_camera_like"])
                and (ri1["is_all_black"] or (same_res and e0["total_bytes"] >= 3 * e1["total_bytes"]))
            ):
                ppt_entry, teacher_entry = e1, e0
            elif (
                ri1["is_camera_like"]
                and (not ri0["is_camera_like"])
                and (ri0["is_all_black"] or (same_res and e1["total_bytes"] >= 3 * e0["total_bytes"]))
            ):
                ppt_entry, teacher_entry = e0, e1
            else:
                scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                ppt_entry = scored[0][2]
                teacher_entry = scored[1][2]

        # True source course duration comes from video tracks (never shrunk to shorter audio!)
        source_video_duration_s = max(float(e["video"]["duration_s"] or e["duration_s"]) for e in stream_entries)
        max_lecture_sec = max(0.0, float(max_lecture_minutes or 0.0) * 60.0)
        is_time_clip = time_range is not None
        clip_start_s = 0.0
        clip_end_s = source_video_duration_s
        if is_time_clip and time_range is not None:
            clip_start_s = max(0.0, float(time_range[0]))
            clip_end_s = min(source_video_duration_s, float(time_range[1]))
            if clip_end_s <= clip_start_s:
                raise ValueError(f"Invalid time_range {time_range} for video duration {source_video_duration_s:.1f}s")
            effective_limit_s = 0.0
            target_duration_s = clip_end_s - clip_start_s
        else:
            effective_limit_s = (
                max_lecture_sec if (max_lecture_sec > 0.0 and max_lecture_sec < source_video_duration_s - 0.5) else 0.0
            )
            target_duration_s = effective_limit_s if effective_limit_s > 0.0 else source_video_duration_s

        # Prepare output directory early so preflight skip can write manifest cleanly
        s_dir = Path(session_dir).resolve()
        actual_run_id = run_id or VersionedRunStore.make_run_id()
        if is_time_clip and not legacy_flat:
            clip_dir = (s_dir / "runs" / actual_run_id).resolve()
            if clip_dir.parent != s_dir / "runs" or (clip_dir / "manifest.json").exists():
                raise ValueError("Time-range clips require a new run ID")
        if legacy_flat:
            artifact_dir = s_dir
            subdirs = ("slides", "blackboard", "sheets") if build_sheets else ("slides", "blackboard")
            for sub in subdirs:
                (artifact_dir / sub).mkdir(parents=True, exist_ok=True)
        else:
            artifact_dir = VersionedRunStore.prepare_run_dir(s_dir, actual_run_id, create_sheets=build_sheets)

        slides_dir = artifact_dir / "slides"
        bb_dir = artifact_dir / "blackboard"
        audio_path = artifact_dir / "audio.mp3"
        manifest_path = artifact_dir / "manifest.json"
        attempt_path = artifact_dir / "attempt.json"

        def _entry_meta(e: dict[str, Any] | None) -> dict[str, Any] | None:
            if e is None:
                return None
            return {
                "width": e["video"]["width"],
                "height": e["video"]["height"],
                "video_codec": e["video"]["codec"],
                "audio_codec": e["audio"]["codec"] if e["audio"] else None,
                "audio_bytes": e["audio"]["total_bytes"] if e["audio"] else None,
                "audio_duration_s": e["audio"]["duration_s"] if e["audio"] else None,
                "duration_s": e["duration_s"],
                "start_offset_s": e["video"].get("start_offset_s", 0.0),
                "file_bytes": e["total_bytes"],
            }

        def _thumbs_static_ppt(thumbs: list[Any]) -> bool:
            if len(thumbs) < 2:
                return False
            for k in range(len(thumbs) - 1):
                m = compute_slide_metrics(thumbs[k], thumbs[k + 1])
                if m["ssim_mean"] < 0.985 or m["mad"] > 1.5:
                    return False
            return True

        def _thumbs_static_camera(thumbs: list[Any]) -> bool:
            if len(thumbs) < 2:
                return False
            for k in range(len(thumbs) - 1):
                m = compute_slide_metrics(thumbs[k], thumbs[k + 1], mask_osd=True)
                if m["ssim_mean"] < 0.95 or m["changed_px_t35"] >= 600 or m["chroma_px_t40"] >= 40:
                    return False
            return True

        # Step 2.5: Strict 3-way AND empty-room preflight gate (0 extra bytes on normal lectures!)
        cached_p_loud: dict[str, Any] | None = None
        cached_t_loud: dict[str, Any] | None = None
        if skip_empty_room and (not is_time_clip) and (not no_audio) and teacher_entry is not None:
            ppt_ri = role_by_idx[ppt_entry["idx"]]
            tea_ri = role_by_idx[teacher_entry["idx"]]
            ppt_candidate_empty = _thumbs_static_ppt(ppt_ri["thumbs"]) and (
                bool(ppt_ri["is_all_black"])
                or (ppt_entry["total_bytes"] < 50 * 1024 * 1024 and source_video_duration_s >= 300.0)
            )
            if ppt_candidate_empty:
                # Gate 3: check 3x10s audio on BOTH streams (reused in Step 3 if not skipped!)
                if ppt_entry["audio"] is not None:
                    cached_p_loud = probe_sparse_audio_loudness(
                        ppt_entry["url"],
                        ppt_entry["audio"],
                        ppt_entry["headers"],
                        workers=min(2, workers),
                        check_all_three=True,
                        conn_pool=conn_pool,
                        http_stats=http_stats,
                    )
                    wire_bytes += cached_p_loud["wire_bytes"]
                if teacher_entry["audio"] is not None:
                    cached_t_loud = probe_sparse_audio_loudness(
                        teacher_entry["url"],
                        teacher_entry["audio"],
                        teacher_entry["headers"],
                        workers=min(2, workers),
                        check_all_three=True,
                        conn_pool=conn_pool,
                        http_stats=http_stats,
                    )
                    wire_bytes += cached_t_loud["wire_bytes"]

                def _loud_quiet(ld: dict[str, Any] | None) -> bool:
                    if ld is None:
                        return True
                    means = ld.get("probe_means_db") or [ld["mean_volume_db"]]
                    return all(float(v) <= -45.0 for v in means)

                if _loud_quiet(cached_p_loud) and _loud_quiet(cached_t_loud):
                    # Expand visual probe from 3 -> 7 frames (0.05, 0.15, 0.35, 0.45, 0.65, 0.75, 0.95)
                    def _fetch_extra_thumbs(
                        entry: dict[str, Any], ri: dict[str, Any], stage_name: str
                    ) -> list[Any]:
                        nonlocal wire_bytes
                        kfs = entry["video"]["keyframes"]
                        existing_map = {
                            int(ri["picked_indices"][i]): ri["thumbs"][i]
                            for i in range(len(ri["picked_indices"]))
                        }
                        extra_idxs = sorted(
                            {
                                max(0, min(len(kfs) - 1, int(len(kfs) * frac)))
                                for frac in (0.05, 0.35, 0.65, 0.95)
                            }
                            - set(existing_map.keys())
                        )
                        if extra_idxs:
                            ex_spans = [(kfs[i]["start"], kfs[i]["end"]) for i in extra_idxs]
                            ex_pay, ex_wire = fetch_byte_ranges(
                                entry["url"],
                                ex_spans,
                                headers=entry["headers"],
                                batch_size=len(extra_idxs),
                                workers=1,
                                label=stage_name,
                                stage=stage_name,
                                conn_pool=conn_pool,
                                http_stats=http_stats,
                            )
                            wire_bytes += ex_wire
                            for j, im in iter_decoded_annexb_keyframes(
                                ex_pay,
                                entry["video"]["avcc"],
                                entry["video"]["width"],
                                entry["video"]["height"],
                                scale_size=(400, 300),
                            ):
                                existing_map[extra_idxs[j]] = np.asarray(im, dtype=np.uint8)
                        return [existing_map[k] for k in sorted(existing_map.keys())]

                    ppt_all_thumbs = _fetch_extra_thumbs(ppt_entry, ppt_ri, "role_probe")
                    cam_all_thumbs = _fetch_extra_thumbs(teacher_entry, tea_ri, "blackboard_probe")
                    ppt_ok_empty = _thumbs_static_ppt(ppt_all_thumbs) and (
                        (not ppt_ri["is_all_black"]) or all(_is_black_frame_arr(t) for t in ppt_all_thumbs)
                    )
                    cam_ok_empty = _thumbs_static_camera(cam_all_thumbs)
                    if ppt_ok_empty and cam_ok_empty:
                        savings_ratio = round(max(0.0, 1.0 - (wire_bytes / float(max(1, original_total_bytes)))), 4)
                        p_mean = cached_p_loud["mean_volume_db"] if cached_p_loud else -91.0
                        t_mean = cached_t_loud["mean_volume_db"] if cached_t_loud else -91.0
                        p_max = cached_p_loud["max_volume_db"] if cached_p_loud else -91.0
                        t_max = cached_t_loud["max_volume_db"] if cached_t_loud else -91.0
                        empty_audio = {
                            "out_mp3_path": None,
                            "skipped": True,
                            "skip_reason": "empty_room_skipped",
                            "audio_sec": 0.0,
                            "file_bytes": 0,
                            "expected_samples": 0,
                            "received_samples": 0,
                            "mean_volume_db": max(p_mean, t_mean),
                            "max_volume_db": max(p_max, t_max),
                            "max_rms": 0.0,
                            "silence_alert": True,
                            "silence_spans": [],
                            "dropped_sec": 0.0,
                            "writer_error": None,
                            "ffmpeg_returncode": None,
                            "drain_timeout": False,
                        }
                        manifest = {
                            "schema_version": "3.3.0",
                            "run_id": actual_run_id if not legacy_flat else "legacy",
                            "course": course,
                            "session": session_name,
                            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                            "stop_reason": "empty_room_skipped",
                            "layout_degraded": layout_degraded,
                            "speed_hint": 1.0,
                            "effective_speed": 1.0,
                            "lecture_captured_sec": 0.0,
                            "capture_backend": "sparse_mp4",
                            "visual_mode": "v3_sparse_mp4",
                            "had_fallback": False,
                            "fallback_reason": None,
                            "visual_anomalies": [],
                            "visual_blind_spots": [],
                            "captured_frames": len(ppt_all_thumbs) + len(cam_all_thumbs),
                            "media_timing": {
                                "source_video_duration_s": round(source_video_duration_s, 3),
                                "target_duration_s": round(target_duration_s, 3),
                                "target_range": [0.0, round(target_duration_s, 3)],
                                "source_audio_duration_s": 0.0,
                                "audio_start_s": 0.0,
                                "mp3_duration_s": 0.0,
                                "playable_audio_range": [0.0, 0.0],
                                "audio_samples_expected": 0,
                                "audio_samples_received": 0,
                                "is_clipped": False,
                                "video_only_tail_verified": False,
                            },
                            "audio": empty_audio,
                            "slides": [],
                            "blackboard": [],
                            "sheets": {"ppt_sheets": [], "bb_sheets": []},
                            "events": [],
                            "sync_points": [],
                            "source_media": {
                                "ppt": _entry_meta(ppt_entry),
                                "teacher": _entry_meta(teacher_entry),
                                "audio_source_role": "skipped",
                                "videos_kept": False,
                                "sparse_stats": {
                                    "original_total_bytes": int(original_total_bytes),
                                    "downloaded_bytes": int(wire_bytes),
                                    "savings_ratio": savings_ratio,
                                    "ppt_interval_s": float(ppt_interval_s),
                                    "ppt_keyframes_fetched": len(ppt_all_thumbs),
                                    "ppt_coarse_keyframes": len(ppt_all_thumbs),
                                    "ppt_refined_keyframes": 0,
                                    "http": http_stats.to_dict(),
                                    "audio_stco_gaps": {"le_100": 0, "b_101_512": 0, "gt_512": 0, "total_gaps": 0},
                                },
                            },
                        }
                        verdict = evaluate_capture_status(manifest, artifact_dir)
                        manifest["capture_status"] = verdict["capture_status"]
                        manifest["audio_ok"] = verdict["audio_ok"]
                        manifest["review_flags"] = verdict["review_flags"]
                        manifest["exit_code"] = verdict["exit_code"]
                        VersionedRunStore.atomic_write_json(manifest_path, manifest)
                        attempt_record = {
                            "run_id": actual_run_id,
                            "session": session_name,
                            "attempt_status": "recorded",
                            "capture_status": verdict["capture_status"],
                            "stop_reason": "empty_room_skipped",
                            "audio_ok": verdict["audio_ok"],
                            "review_flags": verdict["review_flags"],
                            "exit_code": verdict["exit_code"],
                            "visual_mode": "v3_sparse_mp4",
                            "effective_speed": 1.0,
                            "lecture_captured_sec": 0.0,
                            "audio_sec": 0.0,
                            "slides": 0,
                            "blackboard": 0,
                            "downloaded_bytes": int(wire_bytes),
                            "savings_ratio": savings_ratio,
                            "http": http_stats.to_dict(),
                            "manifest_path": _relpath_str(manifest_path, s_dir),
                        }
                        VersionedRunStore.atomic_write_json(attempt_path, attempt_record)
                        if not legacy_flat:
                            manifest["promoted_to_current"] = VersionedRunStore.promote_run(
                                s_dir, actual_run_id, verdict["capture_status"]
                            )
                        elapsed = time.monotonic() - t_start_wall
                        print(
                            f"\n=== Sparse Fetch Summary ({session_name} | run={actual_run_id} | {elapsed:.1f}s) ===",
                            flush=True,
                        )
                        print(
                            f"  EMPTY ROOM   : skipped at preflight "
                            f"({wire_bytes / 1048576.0:.2f} MiB / {original_total_bytes / 1048576.0:.1f} MiB, "
                            f"saved {savings_ratio * 100.0:.1f}%, status={verdict['capture_status']})",
                            flush=True,
                        )
                        return manifest

        # Step 3: Select primary speech audio track (skipped when --no-audio)
        audio_entry: dict[str, Any] | None = None
        audio_role = "skipped"
        audio_stco_gaps = {"le_100": 0, "b_101_512": 0, "gt_512": 0, "total_gaps": 0}
        if no_audio:
            audio_stats: dict[str, Any] = {
                "out_mp3_path": None,
                "skipped": True,
                "skip_reason": "no_audio_flag",
                "audio_sec": 0.0,
                "source_audio_duration_s": 0.0,
                "audio_start_s": 0.0,
                "expected_samples": 0,
                "received_samples": 0,
                "file_bytes": 0,
                "sample_rate": 0,
                "channels": 0,
                "bitrate": str(audio_bitrate),
                "source_role": "skipped",
                "max_volume_db": -91.0,
                "mean_volume_db": -91.0,
                "max_rms": 0.0,
                "silence_alert": False,
                "silence_spans": [],
                "dropped_sec": 0.0,
                "writer_error": None,
                "ffmpeg_returncode": None,
                "drain_timeout": False,
            }
        else:
            pref = (audio_source or "auto").strip().lower()
            has_ppt_a = ppt_entry["audio"] is not None
            has_tea_a = teacher_entry is not None and teacher_entry["audio"] is not None
            if pref == "ppt" and has_ppt_a:
                audio_entry, audio_role = ppt_entry, "ppt"
            elif pref == "teacher" and has_tea_a and teacher_entry is not None:
                audio_entry, audio_role = teacher_entry, "teacher"
            elif has_ppt_a and not has_tea_a:
                audio_entry, audio_role = ppt_entry, "ppt"
            elif has_tea_a and not has_ppt_a and teacher_entry is not None:
                audio_entry, audio_role = teacher_entry, "teacher"
            elif not has_ppt_a and not has_tea_a:
                raise SparseUnsupportedError("No supported AAC audio track found in streams")
            else:
                assert teacher_entry is not None
                if cached_p_loud is not None:
                    p_loud = cached_p_loud
                else:
                    p_loud = probe_sparse_audio_loudness(
                        ppt_entry["url"],
                        ppt_entry["audio"],
                        ppt_entry["headers"],
                        workers=min(2, workers),
                        conn_pool=conn_pool,
                        http_stats=http_stats,
                    )
                    wire_bytes += p_loud["wire_bytes"]
                if cached_t_loud is not None:
                    t_loud = cached_t_loud
                else:
                    t_loud = probe_sparse_audio_loudness(
                        teacher_entry["url"],
                        teacher_entry["audio"],
                        teacher_entry["headers"],
                        workers=min(2, workers),
                        conn_pool=conn_pool,
                        http_stats=http_stats,
                    )
                    wire_bytes += t_loud["wire_bytes"]
                print(
                    f"[SPARSE] Audio loudness probe: ppt={p_loud['mean_volume_db']}dB "
                    f"teacher={t_loud['mean_volume_db']}dB",
                    flush=True,
                )
                if _prefer_teacher_audio(ppt_entry["audio"], teacher_entry["audio"], p_loud, t_loud, target_duration_s):
                    audio_entry, audio_role = teacher_entry, "teacher"
                else:
                    audio_entry, audio_role = ppt_entry, "ppt"

            # Step 4: Pipeline 1.0x audio directly into ffmpeg stdin (no temp AAC disk file)
            audio_stco_gaps = _compute_stco_gap_buckets(audio_entry["audio"]["chunks"])
            print(
                f"[INFO] [{session_name}] Sparse extracting audio from {audio_role} stream "
                f"({audio_entry['audio']['total_bytes'] / 1048576.0:.2f} MiB raw AAC)...",
                flush=True,
            )
            audio_stats, w_audio = extract_sparse_audio_to_mp3(
                audio_entry["url"],
                audio_entry["audio"],
                audio_path,
                headers=audio_entry["headers"],
                bitrate=audio_bitrate,
                workers=workers,
                batch_size=500,
                max_duration_s=0.0 if is_time_clip else effective_limit_s,
                start_time_s=clip_start_s if is_time_clip else None,
                end_time_s=clip_end_s if is_time_clip else None,
                source_role=audio_role,
                conn_pool=conn_pool,
                http_stats=http_stats,
            )
            wire_bytes += w_audio

        # Step 5: Two-pass low-budget adaptive PPT fetch with single 400x300 streaming decode + winners-only 1080p
        pv = ppt_entry["video"]
        pool_ppt_kfs = pv["keyframes"]
        if is_time_clip:
            filtered_ppt = [
                k for k in pool_ppt_kfs if (clip_start_s - 2.0) <= float(k["pts_s"]) <= (clip_end_s + 2.0)
            ]
            if not filtered_ppt and pool_ppt_kfs:
                mid = (clip_start_s + clip_end_s) * 0.5
                filtered_ppt = [min(pool_ppt_kfs, key=lambda k: abs(float(k["pts_s"]) - mid))]
            pool_ppt_kfs = filtered_ppt

        coarse_kfs = _select_periodic_keyframes(
            pool_ppt_kfs, ppt_interval_s, max_duration_s=0.0 if is_time_clip else effective_limit_s
        )
        print(
            f"[INFO] [{session_name}] Sparse fetching {len(coarse_kfs)}/{len(pv['keyframes'])} coarse PPT keyframes "
            f"({pv['width']}x{pv['height']}, interval={ppt_interval_s:g}s)...",
            flush=True,
        )
        coarse_spans = [(k["start"], k["end"]) for k in coarse_kfs]
        coarse_payloads, w_ppt = fetch_byte_ranges(
            ppt_entry["url"],
            coarse_spans,
            headers=ppt_entry["headers"],
            batch_size=20,
            workers=workers,
            label="ppt",
            stage="ppt_coarse",
            conn_pool=conn_pool,
            http_stats=http_stats,
        )
        wire_bytes += w_ppt

        crop_box = trim_ppt_margins((0, 0, pv["width"], pv["height"])) if trim_ppt_margins_flag else None

        # Compare thumbnails first, then decode the retained frames at full size.
        coarse_thumbs: list[Any] = [
            np.asarray(im, dtype=np.uint8)
            for _, im in iter_decoded_annexb_keyframes(
                coarse_payloads,
                pv["avcc"],
                pv["width"],
                pv["height"],
                scale_size=(400, 300),
                crop_box=crop_box,
            )
        ]

        # Pass 2: targeted secondary sampling within <= 10% byte budget (2 MiB floor for tiny test clips)
        max_refine_bytes = max(2 * 1024 * 1024, int(w_ppt * 0.10))
        refine_kfs, blind_spots = _plan_adaptive_refinement_kfs(
            pool_ppt_kfs,
            coarse_kfs,
            coarse_thumbs,
            max_refine_bytes=max_refine_bytes,
            max_duration_s=0.0 if is_time_clip else effective_limit_s,
        )

        merged_items: list[tuple[dict[str, Any], bytes, Any]] = [
            (coarse_kfs[i], coarse_payloads[i], coarse_thumbs[i]) for i in range(len(coarse_kfs))
        ]
        if refine_kfs:
            print(
                f"[INFO] [{session_name}] Adaptive refinement: fetching {len(refine_kfs)} targeted keyframe(s) "
                f"(budget={max_refine_bytes / 1048576.0:.2f} MiB)...",
                flush=True,
            )
            ref_spans = [(k["start"], k["end"]) for k in refine_kfs]
            ref_payloads, w_ref = fetch_byte_ranges(
                ppt_entry["url"],
                ref_spans,
                headers=ppt_entry["headers"],
                batch_size=20,
                workers=workers,
                label="ppt_refine",
                stage="ppt_refine",
                conn_pool=conn_pool,
                http_stats=http_stats,
            )
            wire_bytes += w_ref
            ref_thumbs = [
                np.asarray(im, dtype=np.uint8)
                for _, im in iter_decoded_annexb_keyframes(
                    ref_payloads,
                    pv["avcc"],
                    pv["width"],
                    pv["height"],
                    scale_size=(400, 300),
                    crop_box=crop_box,
                )
            ]
            for i in range(len(refine_kfs)):
                merged_items.append((refine_kfs[i], ref_payloads[i], ref_thumbs[i]))
        del coarse_thumbs, coarse_payloads

        # Deduplicate by sample_idx and sort strictly by true display pts_s
        dedup_map: dict[int, tuple[dict[str, Any], bytes, Any]] = {}
        for kf, pay, th in merged_items:
            dedup_map[int(kf["sample_idx"])] = (kf, pay, th)
        ordered_items = sorted(dedup_map.values(), key=lambda x: (float(x[0]["pts_s"]), int(x[0]["sample_idx"])))
        ordered_kfs = [x[0] for x in ordered_items]
        ordered_payloads = [x[1] for x in ordered_items]
        ordered_thumbs = [x[2] for x in ordered_items]
        del merged_items, dedup_map, ordered_items

        # Pass 3: run SlideDeduplicator(defer_save=True) on 400x300 thumbs -> decode ONLY winners at 1080p!
        dedup = SlideDeduplicator(out_dir=slides_dir, ink_debounce_frames=1, defer_save=True)
        ppt_flip_times: list[float] = []
        for idx_f, thumb_u8 in enumerate(ordered_thumbs):
            ts = float(ordered_kfs[idx_f]["pts_s"])
            ev = dedup.process_frame(thumb_u8, lecture_ts=ts, frame_id=idx_f)
            if ev == "flip":
                ppt_flip_times.append(ts)
        slide_records = dedup.finalize()
        del ordered_thumbs

        win_payload_idxs = sorted(set(dedup.winning_frame_ids.values()))
        slides_by_payload: dict[int, list[int]] = {}
        for s_idx, p_idx in dedup.winning_frame_ids.items():
            slides_by_payload.setdefault(p_idx, []).append(s_idx)

        if win_payload_idxs:
            win_samples = [ordered_payloads[i] for i in win_payload_idxs]

            def _save_png(task: tuple[Any, Path]) -> None:
                im_obj, out_p = task
                im_obj.save(out_p, format="PNG", compress_level=6)

            with ThreadPoolExecutor(max_workers=4) as save_pool:
                save_futs = []
                for pos_w, frame in iter_decoded_annexb_keyframes(
                    win_samples,
                    pv["avcc"],
                    pv["width"],
                    pv["height"],
                    scale_size=None,
                    crop_box=crop_box,
                ):
                    orig_p_idx = win_payload_idxs[pos_w]
                    for s_idx in slides_by_payload.get(orig_p_idx, ()):
                        save_futs.append(save_pool.submit(_save_png, (frame, slides_dir / f"slide_{s_idx:02d}.png")))
                for fut in save_futs:
                    fut.result()

        captured_frames = len(ordered_kfs)
        del ordered_payloads

        # Step 6: Fetch & stream-decode sparse blackboard keyframes aligned to PPT flips
        bb_records = []
        bb_entry = teacher_entry if teacher_entry is not None else (ppt_entry if single_primary_role != "direct_ppt" else None)
        if not no_blackboard and bb_entry is not None:
            tv = bb_entry["video"]
            pool_bb_kfs = tv["keyframes"]
            if is_time_clip:
                pool_bb_kfs = [
                    k for k in pool_bb_kfs if (clip_start_s - 8.0) <= float(k["pts_s"]) <= (clip_end_s + 2.0)
                ]
            bb_kfs = _select_blackboard_keyframes(
                pool_bb_kfs, ppt_flip_times, max_frames=max_bb_frames, max_duration_s=0.0 if is_time_clip else effective_limit_s
            )
            if bb_kfs:
                print(
                    f"[INFO] [{session_name}] Sparse fetching {len(bb_kfs)}/{len(tv['keyframes'])} teacher/board keyframes "
                    f"({tv['width']}x{tv['height']})...",
                    flush=True,
                )
                bb_spans = [(k["start"], k["end"]) for k in bb_kfs]
                bb_payloads, w_bb = fetch_byte_ranges(
                    bb_entry["url"],
                    bb_spans,
                    headers=bb_entry["headers"],
                    batch_size=15,
                    workers=workers,
                    label="blackboard",
                    stage="blackboard",
                    conn_pool=conn_pool,
                    http_stats=http_stats,
                )
                wire_bytes += w_bb
                tracker = BlackboardTracker(out_dir=bb_dir)
                flip_idx = 0
                sorted_flips = sorted(ppt_flip_times)
                for idx_b, frame in iter_decoded_annexb_keyframes(bb_payloads, tv["avcc"], tv["width"], tv["height"]):
                    ts = float(bb_kfs[idx_b]["pts_s"])
                    while flip_idx < len(sorted_flips) and ts >= sorted_flips[flip_idx]:
                        tracker.flush_on_slide_flip()
                        flip_idx += 1
                    tracker.process_frame(frame, lecture_ts=ts)
                bb_records = tracker.finalize()
                del bb_payloads

        # Step 7: Normalize paths, build sync_points & contact sheets, emit manifest
        slide_dicts = []
        for s in slide_records:
            d = s.to_dict()
            d["path"] = _relpath_str(d["path"], artifact_dir)
            slide_dicts.append(d)
        bb_dicts = []
        for b in bb_records:
            d = b.to_dict()
            d["raw_path"] = _relpath_str(d["raw_path"], artifact_dir)
            d["enhanced_path"] = _relpath_str(d["enhanced_path"], artifact_dir)
            bb_dicts.append(d)

        mp3_dur_s = float(audio_stats.get("audio_sec") or 0.0)
        audio_start_s = float(audio_entry["audio"].get("start_offset_s") or 0.0) if audio_entry is not None else 0.0
        lecture_captured_sec = round(target_duration_s or mp3_dur_s, 2)
        if is_time_clip:
            stop_reason = "time_range_clip"
        elif effective_limit_s > 0.0:
            stop_reason = "max_lecture_minutes_reached"
        else:
            stop_reason = "video_ended"
        savings_ratio = round(max(0.0, 1.0 - (wire_bytes / float(max(1, original_total_bytes)))), 4)

        manifest = {
            "schema_version": "3.3.0",
            "run_id": actual_run_id if not legacy_flat else "legacy",
            "course": course,
            "session": session_name,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "stop_reason": stop_reason,
            "layout_degraded": layout_degraded,
            "speed_hint": 1.0,
            "effective_speed": 1.0,
            "lecture_captured_sec": lecture_captured_sec,
            "capture_backend": "sparse_mp4",
            "visual_mode": "v3_sparse_mp4",
            "had_fallback": False,
            "fallback_reason": None,
            "visual_anomalies": [],
            "visual_blind_spots": blind_spots,
            "captured_frames": captured_frames,
            "media_timing": {
                "source_video_duration_s": round(source_video_duration_s, 3),
                "target_duration_s": round(target_duration_s, 3),
                "target_range": [round(clip_start_s, 3), round(clip_end_s, 3)] if is_time_clip else [0.0, round(target_duration_s, 3)],
                "source_audio_duration_s": round(float(audio_entry["audio"].get("duration_s") or 0.0), 3) if audio_entry is not None else 0.0,
                "audio_start_s": round(audio_start_s, 3),
                "mp3_duration_s": round(mp3_dur_s, 3),
                "playable_audio_range": (
                    [round(clip_start_s, 3), round(clip_start_s + mp3_dur_s, 3)]
                    if (is_time_clip and not no_audio)
                    else [round(audio_start_s, 3), round(audio_start_s + mp3_dur_s, 3)]
                ),
                "audio_samples_expected": int(audio_stats.get("expected_samples") or 0),
                "audio_samples_received": int(audio_stats.get("received_samples") or 0),
                "is_clipped": bool(is_time_clip or effective_limit_s > 0.0),
                "video_only_tail_verified": bool((not is_time_clip) and target_duration_s > 0.0 and mp3_dur_s >= target_duration_s - 1.0),
            },
            "audio": audio_stats,
            "slides": slide_dicts,
            "blackboard": bb_dicts,
            "events": [],
            "sync_points": (
                []
                if no_audio
                else _build_exact_sync_points(
                    mp3_dur_s,
                    course_duration_s=target_duration_s,
                    audio_start_s=clip_start_s if is_time_clip else audio_start_s,
                    step_s=10.0,
                )
            ),
            "source_media": {
                "ppt": _entry_meta(ppt_entry),
                "teacher": _entry_meta(teacher_entry),
                "audio_source_role": audio_role,
                "videos_kept": False,
                "sparse_stats": {
                    "original_total_bytes": int(original_total_bytes),
                    "downloaded_bytes": int(wire_bytes),
                    "savings_ratio": savings_ratio,
                    "ppt_interval_s": float(ppt_interval_s),
                    "ppt_keyframes_fetched": len(ordered_kfs),
                    "ppt_coarse_keyframes": len(coarse_kfs),
                    "ppt_refined_keyframes": len(refine_kfs),
                    "http": http_stats.to_dict(),
                    "audio_stco_gaps": audio_stco_gaps,
                },
            },
        }
        if build_sheets:
            sheets = _rebuild_sheets(artifact_dir, manifest)
        else:
            sheets = {"ppt_sheets": [], "bb_sheets": []}
        manifest["sheets"] = sheets

        verdict = evaluate_capture_status(manifest, artifact_dir)
        manifest["capture_status"] = verdict["capture_status"]
        manifest["audio_ok"] = verdict["audio_ok"]
        manifest["review_flags"] = verdict["review_flags"]
        manifest["exit_code"] = verdict["exit_code"]

        VersionedRunStore.atomic_write_json(manifest_path, manifest)
        attempt_record = {
            "run_id": actual_run_id,
            "session": session_name,
            "attempt_status": "recorded" if verdict["exit_code"] == 0 else "failed",
            "capture_status": verdict["capture_status"],
            "stop_reason": stop_reason,
            "audio_ok": verdict["audio_ok"],
            "review_flags": verdict["review_flags"],
            "exit_code": verdict["exit_code"],
            "visual_mode": "v3_sparse_mp4",
            "effective_speed": 1.0,
            "lecture_captured_sec": lecture_captured_sec,
            "audio_sec": mp3_dur_s,
            "slides": len(slide_dicts),
            "blackboard": len(bb_dicts),
            "downloaded_bytes": int(wire_bytes),
            "savings_ratio": savings_ratio,
            "http": http_stats.to_dict(),
            "manifest_path": _relpath_str(manifest_path, s_dir),
        }
        VersionedRunStore.atomic_write_json(attempt_path, attempt_record)

        # NEVER overwrite current.json for a partial time-range rescue clip!
        if not legacy_flat and not is_time_clip:
            manifest["promoted_to_current"] = VersionedRunStore.promote_run(
                s_dir, actual_run_id, verdict["capture_status"]
            )
        else:
            manifest["promoted_to_current"] = False

        elapsed = time.monotonic() - t_start_wall
        print(f"\n=== Sparse Fetch Summary ({session_name} | run={actual_run_id} | {elapsed:.1f}s) ===")
        print(f"  Artifact dir : {artifact_dir}")
        print(
            f"  Bandwidth    : {wire_bytes / 1048576.0:.2f} MiB / {original_total_bytes / 1048576.0:.1f} MiB "
            f"(saved {savings_ratio * 100.0:.1f}%, {http_stats.requests} reqs)"
        )
        print(
            f"  Status       : {verdict['capture_status']} "
            f"(stop={stop_reason}, audio_ok={verdict['audio_ok']}, exit={verdict['exit_code']})"
        )
        if no_audio:
            print("  Audio MP3    : (skipped via --no-audio)")
        else:
            print(
                f"  Audio MP3    : {audio_path} ({audio_stats.get('file_bytes', 0) / 1048576.0:.2f} MiB, "
                f"{mp3_dur_s:.1f}s / {target_duration_s:.1f}s, src={audio_role}, max_rms={audio_stats.get('max_rms', 0):.0f})"
            )
        print(
            f"  Slides saved : {len(slide_dicts)} (coarse={len(coarse_kfs)}, refined={len(refine_kfs)}) "
            f"-> {len(sheets['ppt_sheets'])} PPT sheet(s)"
        )
        print(f"  Blackboard   : {len(bb_dicts)} -> {len(sheets['bb_sheets'])} BB sheet(s)")
        if verdict["review_flags"]:
            print(f"  Flags        : {verdict['review_flags']}")
        return manifest
    finally:
        conn_pool.close_all()
