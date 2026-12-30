"""Sparse HTTP multipart/byteranges MP4 unpacker (v3.2).

Reads MP4 indexes and probes, then extracts:
  - The MP4 `moov` index table (~1-3 MiB) with `elst`, `ctts`, and `stts` display timing
  - The full AAC audio track streamed directly to disk (bounded RAM)
  - Sampled native-resolution H.264 IDR keyframes + low-budget adaptive refinement

Hardening:
  - Pre-read status & Content-Length validation (0 body reads on unexpected 200 / oversize)
  - RFC 9110 §15.3.7.2 merged/out-of-order multipart/byteranges slicer, missing-span-only retry
  - Thread-local persistent HTTP/1.1 keep-alive connection pool (safe fallback if unsupported)
  - Cross-origin redirect stripping for Cookie/Authorization; 401/403 stop; 429 Retry-After
"""

from __future__ import annotations

import bisect
import http.client
import os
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
from core.media_http import _SafeRedirectHandler, _origin_tuple, _strip_sensitive_cross_origin
from core.video_ingest import (
    _build_exact_sync_points,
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


class _HttpStats:
    """Thread-safe accumulator for HTTP response body accounting (excludes headers)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.ok_bytes = 0
        self.retry_bytes = 0
        self.failed_bytes = 0

    def record(self, *, ok_bytes: int = 0, retry_bytes: int = 0, failed_bytes: int = 0) -> None:
        with self._lock:
            self.requests += 1
            self.ok_bytes += int(ok_bytes)
            self.retry_bytes += int(retry_bytes)
            self.failed_bytes += int(failed_bytes)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self.ok_bytes + self.retry_bytes + self.failed_bytes

    def to_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "requests": self.requests,
                "ok_bytes": self.ok_bytes,
                "retry_bytes": self.retry_bytes,
                "failed_bytes": self.failed_bytes,
                "total_bytes": self.ok_bytes + self.retry_bytes + self.failed_bytes,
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
        http_stats.record(ok_bytes=len(head))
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
        http_stats.record(ok_bytes=len(tail_buf))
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
        add_len = len(tok) + (2 if cur else 0)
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
) -> tuple[list[bytes], int]:
    """Fetch one range batch, retrying ONLY missing spans and respecting 401/403/429."""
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

        # Deduplicate pending spans while preserving order
        uniq_pending = list(dict.fromkeys(pending))
        rng_val = ", ".join(f"{s}-{e}" for s, e in uniq_pending)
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
                    http_stats.record(ok_bytes=len(body))
                else:
                    http_stats.record(retry_bytes=len(body))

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
                http_stats.record(failed_bytes=0)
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
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> tuple[list[bytes], int]:
    """Fetch an ordered list of byte spans via concurrent HTTP multipart/byteranges."""
    if not spans:
        return [], 0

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


def probe_sparse_audio_loudness(
    url: str,
    audio_track: dict[str, Any],
    headers: dict[str, str],
    *,
    workers: int = 2,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> dict[str, Any]:
    """Fetch a small slice of AAC chunks via multi-range and measure volume in dB."""
    ffmpeg = _require_tool("ffmpeg")
    chunks = audio_track["chunks"]
    if not chunks:
        return {"mean_volume_db": -91.0, "max_volume_db": -91.0, "has_speech": False, "wire_bytes": 0}

    wire_sum = 0

    def _measure_at(frac: float) -> tuple[float, float]:
        nonlocal wire_sum
        n_pick = min(150, len(chunks))
        start_i = max(0, min(len(chunks) - n_pick, int(len(chunks) * frac)))
        picked = chunks[start_i : start_i + n_pick]
        spans = [(c["start"], c["end"]) for c in picked]
        payloads, wire = fetch_byte_ranges(
            url,
            spans,
            headers=headers,
            batch_size=150,
            workers=workers,
            label="audio_probe",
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
        return (
            _parse_db_value(err, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0),
            _parse_db_value(err, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0),
        )

    mean_db, max_db = _measure_at(0.15)
    if mean_db <= -65.0 and len(chunks) > 400:
        alt_mean, alt_max = _measure_at(0.50)
        if alt_mean > mean_db:
            mean_db, max_db = alt_mean, alt_max

    return {
        "mean_volume_db": round(mean_db, 2),
        "max_volume_db": round(max_db, 2),
        "has_speech": bool(mean_db > -65.0),
        "wire_bytes": int(wire_sum),
    }


def iter_decoded_annexb_keyframes(
    raw_samples: list[bytes],
    avcc: dict[str, Any],
    width: int,
    height: int,
    *,
    batch_size: int = 16,
) -> Iterator[tuple[int, Any]]:
    """Yield `(index, PIL.Image)` decoding at most `batch_size` H.264 IDR frames at once."""
    from PIL import Image

    if not raw_samples:
        return
    ffmpeg = _require_tool("ffmpeg")
    frame_bytes = int(width) * int(height) * 3

    def _decode_one(raw_s: bytes) -> Any:
        annexb = avcc_sample_to_annexb(raw_s, avcc)
        proc = subprocess.run(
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
        if proc.returncode != 0 or len(proc.stdout) < frame_bytes:
            raise SparseUnsupportedError("Failed to decode H.264 keyframe via FFmpeg")
        return Image.frombytes("RGB", (int(width), int(height)), proc.stdout[:frame_bytes])

    for i in range(0, len(raw_samples), batch_size):
        chunk = raw_samples[i : i + batch_size]
        stream_data = b"".join(avcc_sample_to_annexb(s, avcc) for s in chunk)
        proc = subprocess.run(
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
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            input=stream_data,
            capture_output=True,
            timeout=60,
        )
        expected = len(chunk) * frame_bytes
        if proc.returncode == 0 and len(proc.stdout) == expected:
            out_buf = proc.stdout
            for k in range(len(chunk)):
                off = k * frame_bytes
                yield (i + k, Image.frombytes("RGB", (int(width), int(height)), out_buf[off : off + frame_bytes]))
            del out_buf
        else:
            for k, raw_s in enumerate(chunk):
                yield (i + k, _decode_one(raw_s))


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


def probe_sparse_stream_role(
    url: str,
    video_track: dict[str, Any],
    headers: dict[str, str],
    *,
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> dict[str, Any]:
    """Sample 3 keyframes via multi-range to classify PPT vs classroom/chalkboard."""
    kfs = video_track["keyframes"]
    if not kfs:
        return {"ppt_score": 0.0, "roles": [], "wire_bytes": 0}
    picks = sorted({max(0, min(len(kfs) - 1, int(len(kfs) * frac))) for frac in (0.15, 0.45, 0.75)})
    spans = [(kfs[i]["start"], kfs[i]["end"]) for i in picks]
    payloads, wire = fetch_byte_ranges(
        url, spans, headers=headers, batch_size=3, workers=1, label="role_probe", conn_pool=conn_pool, http_stats=http_stats
    )
    scores: list[float] = []
    roles: list[str] = []
    for _, im in iter_decoded_annexb_keyframes(payloads, video_track["avcc"], video_track["width"], video_track["height"], batch_size=3):
        sc, role = _score_ppt_frame(im)
        scores.append(sc)
        roles.append(role)
    return {
        "ppt_score": round(float(statistics.median(scores)) if scores else 0.0, 3),
        "roles": roles,
        "wire_bytes": int(wire),
    }


def extract_sparse_audio_to_mp3(
    url: str,
    audio_track: dict[str, Any],
    out_mp3_path: Path,
    *,
    headers: dict[str, str],
    bitrate: str = "96k",
    workers: int = 2,
    batch_size: int = 250,
    max_duration_s: float = 0.0,
    source_role: str = "ppt",
    conn_pool: _KeepAlivePool | None = None,
    http_stats: _HttpStats | None = None,
) -> tuple[dict[str, Any], int]:
    """Stream AAC chunks in bounded sliding windows directly to disk, then encode mono MP3."""
    ffmpeg = _require_tool("ffmpeg")
    mp3_path = Path(out_mp3_path).resolve()
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_aac = mp3_path.with_name(f".tmp_sparse_{os.getpid()}.aac")

    all_chunks = audio_track["chunks"]
    expected_total_samples = int(audio_track.get("expected_samples") or sum(len(c["sample_sizes"]) for c in all_chunks))
    if max_duration_s and max_duration_s > 0.0:
        chunks = [c for c in all_chunks if float(c["pts_s"]) <= float(max_duration_s) + 0.5]
        expected_samples = sum(len(c["sample_sizes"]) for c in chunks)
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

    cancel_event = threading.Event()
    version_state: dict[str, Any] = {}
    version_lock = threading.Lock()
    wire_total = 0
    received_samples = 0
    done_spans = 0
    start_wall = time.monotonic()
    last_log = start_wall

    try:
        window_size = max(1, int(workers) * 2)
        with tmp_aac.open("wb") as fh:
            for w_start in range(0, len(batches), window_size):
                w_batches = batches[w_start : w_start + window_size]
                w_groups = chunk_groups[w_start : w_start + window_size]

                def _fetch_group(b: list[tuple[int, int]]) -> tuple[list[bytes], int]:
                    return _fetch_single_batch(
                        url,
                        b,
                        headers=headers,
                        timeout=45.0,
                        max_retries=4,
                        label="audio",
                        conn_pool=conn_pool,
                        http_stats=http_stats,
                        cancel_event=cancel_event,
                        version_state=version_state,
                        version_lock=version_lock,
                    )

                if len(w_batches) == 1 or workers <= 1:
                    w_results = [_fetch_group(b) for b in w_batches]
                else:
                    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                        w_results = list(pool.map(_fetch_group, w_batches))

                for grp, (payloads, wb) in zip(w_groups, w_results):
                    wire_total += wb
                    done_spans += len(grp)
                    for ch, raw in zip(grp, payloads):
                        p = 0
                        for sz in ch["sample_sizes"]:
                            sample = raw[p : p + sz]
                            p += sz
                            if sample:
                                fh.write(wrap_aac_adts(sample, object_type=aot, freq_idx=fi, chan_cfg=cc))
                                received_samples += 1
                del w_results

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

        elapsed_a = max(0.001, time.monotonic() - start_wall)
        print(
            f"  [SPARSE] audio: done {done_spans} chunks ({wire_total / 1048576.0:.2f} MiB "
            f"in {elapsed_a:.1f}s, {wire_total / 1048576.0 / elapsed_a:.2f} MiB/s)",
            flush=True,
        )

        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-y", "-f", "aac", "-i", str(tmp_aac)]
        if max_duration_s and max_duration_s > 0.0:
            cmd.extend(["-t", f"{float(max_duration_s):.3f}"])
        cmd.extend(
            [
                "-ac",
                "1",
                "-ar",
                "44100",
                "-c:a",
                "libmp3lame",
                "-b:a",
                str(bitrate),
                "-af",
                "silencedetect=noise=-55dB:d=5,volumedetect",
                str(mp3_path),
            ]
        )
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=300)
        stderr = proc.stderr or ""
        silence_spans = _parse_silence_spans(stderr)
        mean_db = _parse_db_value(stderr, r"mean_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        max_db = _parse_db_value(stderr, r"max_volume:\s*([-\d.inf]+)\s*dB", default=-91.0)
        max_rms = 0.0 if max_db <= -90.0 else round(32767.0 * (10.0 ** (max_db / 20.0)), 2)

        file_bytes = mp3_path.stat().st_size if mp3_path.is_file() else 0
        probe = probe_audio_fast(mp3_path) if (proc.returncode == 0 and mp3_path.is_file()) else {}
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
                "sample_rate": 44100,
                "channels": 1,
                "bitrate": str(bitrate),
                "source_role": str(source_role),
                "max_volume_db": round(max_db, 2),
                "mean_volume_db": round(mean_db, 2),
                "max_rms": max_rms,
                "silence_alert": bool(max_rms < 20.0),
                "silence_spans": silence_spans,
                "dropped_sec": 0.0,
                "writer_error": None if proc.returncode == 0 else (stderr.strip()[:400] or f"ffmpeg_exit_{proc.returncode}"),
                "ffmpeg_returncode": int(proc.returncode),
                "drain_timeout": False,
            },
            int(wire_total),
        )
    finally:
        if tmp_aac.is_file():
            try:
                tmp_aac.unlink()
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
    audio_bitrate: str = "96k",
    trim_ppt_margins_flag: bool = False,
    no_blackboard: bool = False,
    max_lecture_minutes: float = 0.0,
    workers: int = 2,
    run_id: str | None = None,
    legacy_flat: bool = False,
) -> dict[str, Any]:
    """Sparse dual/single remote MP4 ingestion with bounded RAM & adaptive refinement."""
    from vision.blackboard import BlackboardTracker
    from vision.slide_dedup import SlideDeduplicator, to_canonical_rgb, trim_ppt_margins

    if not stream_urls:
        raise ValueError("ingest_sparse_streams requires at least 1 stream URL")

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
            sz = head_content_length(u, uh, conn_pool=conn_pool)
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

        # Step 2: Classify PPT vs teacher stream roles visually (never by file size alone!)
        if len(stream_entries) == 1:
            ppt_entry = stream_entries[0]
            teacher_entry = None
            layout_degraded: str | None = "single_video_only"
            role_info = probe_sparse_stream_role(
                ppt_entry["url"], ppt_entry["video"], ppt_entry["headers"], conn_pool=conn_pool, http_stats=http_stats
            )
            wire_bytes += role_info["wire_bytes"]
            single_primary_role = max(set(role_info["roles"]), key=role_info["roles"].count) if role_info["roles"] else "direct_ppt"
        else:
            layout_degraded = None
            single_primary_role = "direct_ppt"
            max_px = max(e["video"]["width"] * e["video"]["height"] for e in stream_entries)
            min_px = min(e["video"]["width"] * e["video"]["height"] for e in stream_entries)
            scored: list[tuple[float, int, dict[str, Any]]] = []
            for e in stream_entries:
                ri = probe_sparse_stream_role(
                    e["url"], e["video"], e["headers"], conn_pool=conn_pool, http_stats=http_stats
                )
                wire_bytes += ri["wire_bytes"]
                sc = float(ri["ppt_score"])
                px = e["video"]["width"] * e["video"]["height"]
                if min_px > 0 and max_px >= 1.5 * min_px and px == max_px:
                    sc += 0.35
                scored.append((sc, -e["total_bytes"], e))
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            ppt_entry = scored[0][2]
            teacher_entry = scored[1][2]

        # True source course duration comes from video tracks (never shrunk to shorter audio!)
        source_video_duration_s = max(float(e["video"]["duration_s"] or e["duration_s"]) for e in stream_entries)
        max_lecture_sec = max(0.0, float(max_lecture_minutes or 0.0) * 60.0)
        effective_limit_s = (
            max_lecture_sec if (max_lecture_sec > 0.0 and max_lecture_sec < source_video_duration_s - 0.5) else 0.0
        )
        target_duration_s = effective_limit_s if effective_limit_s > 0.0 else source_video_duration_s

        # Step 3: Select primary speech audio track (prefer smaller stream on tie)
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
            p_loud = probe_sparse_audio_loudness(
                ppt_entry["url"], ppt_entry["audio"], ppt_entry["headers"],
                workers=min(2, workers), conn_pool=conn_pool, http_stats=http_stats,
            )
            t_loud = probe_sparse_audio_loudness(
                teacher_entry["url"], teacher_entry["audio"], teacher_entry["headers"],
                workers=min(2, workers), conn_pool=conn_pool, http_stats=http_stats,
            )
            wire_bytes += p_loud["wire_bytes"] + t_loud["wire_bytes"]
            print(
                f"[SPARSE] Audio loudness probe: ppt={p_loud['mean_volume_db']}dB "
                f"teacher={t_loud['mean_volume_db']}dB",
                flush=True,
            )
            if p_loud["has_speech"] and not t_loud["has_speech"]:
                audio_entry, audio_role = ppt_entry, "ppt"
            elif t_loud["has_speech"] and not p_loud["has_speech"]:
                audio_entry, audio_role = teacher_entry, "teacher"
            elif p_loud["mean_volume_db"] >= t_loud["mean_volume_db"] - 6.0 and ppt_entry["total_bytes"] <= teacher_entry["total_bytes"]:
                audio_entry, audio_role = ppt_entry, "ppt"
            elif t_loud["mean_volume_db"] > p_loud["mean_volume_db"] + 6.0:
                audio_entry, audio_role = teacher_entry, "teacher"
            else:
                audio_entry, audio_role = (
                    (ppt_entry, "ppt") if ppt_entry["total_bytes"] <= teacher_entry["total_bytes"] else (teacher_entry, "teacher")
                )

        # Prepare output directory
        s_dir = Path(session_dir).resolve()
        actual_run_id = run_id or VersionedRunStore.make_run_id()
        if legacy_flat:
            artifact_dir = s_dir
            for sub in ("slides", "blackboard", "sheets"):
                (artifact_dir / sub).mkdir(parents=True, exist_ok=True)
        else:
            artifact_dir = VersionedRunStore.prepare_run_dir(s_dir, actual_run_id)

        slides_dir = artifact_dir / "slides"
        bb_dir = artifact_dir / "blackboard"
        audio_path = artifact_dir / "audio.mp3"
        manifest_path = artifact_dir / "manifest.json"
        attempt_path = artifact_dir / "attempt.json"

        # Step 4: Stream full 1.0x audio to disk in bounded batches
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
            batch_size=250,
            max_duration_s=effective_limit_s,
            source_role=audio_role,
            conn_pool=conn_pool,
            http_stats=http_stats,
        )
        wire_bytes += w_audio

        # Step 5: Two-pass low-budget adaptive PPT keyframe fetch + streaming bounded-memory dedup
        pv = ppt_entry["video"]
        coarse_kfs = _select_periodic_keyframes(pv["keyframes"], ppt_interval_s, max_duration_s=effective_limit_s)
        print(
            f"[INFO] [{session_name}] Sparse fetching {len(coarse_kfs)}/{len(pv['keyframes'])} coarse PPT keyframes "
            f"({pv['width']}x{pv['height']}, interval={ppt_interval_s:g}s)...",
            flush=True,
        )
        coarse_spans = [(k["start"], k["end"]) for k in coarse_kfs]
        coarse_payloads, w_ppt = fetch_byte_ranges(
            ppt_entry["url"], coarse_spans, headers=ppt_entry["headers"],
            batch_size=20, workers=workers, label="ppt",
            conn_pool=conn_pool, http_stats=http_stats,
        )
        wire_bytes += w_ppt

        # Pass 1: decode in 16-frame batches keeping ONLY 400x300 thumbnails (immediately frees 1080p images!)
        coarse_thumbs: list[Any] = []
        for _, im in iter_decoded_annexb_keyframes(coarse_payloads, pv["avcc"], pv["width"], pv["height"], batch_size=16):
            if trim_ppt_margins_flag:
                im = im.crop(trim_ppt_margins((0, 0, im.width, im.height)))
            coarse_thumbs.append(to_canonical_rgb(im).astype("uint8"))

        # Pass 2: targeted secondary sampling within <= 10% byte budget (2 MiB floor for tiny test clips)
        max_refine_bytes = max(2 * 1024 * 1024, int(w_ppt * 0.10))
        refine_kfs, blind_spots = _plan_adaptive_refinement_kfs(
            pv["keyframes"], coarse_kfs, coarse_thumbs,
            max_refine_bytes=max_refine_bytes, max_duration_s=effective_limit_s,
        )
        del coarse_thumbs

        merged_pairs: list[tuple[dict[str, Any], bytes]] = list(zip(coarse_kfs, coarse_payloads))
        if refine_kfs:
            print(
                f"[INFO] [{session_name}] Adaptive refinement: fetching {len(refine_kfs)} targeted keyframe(s) "
                f"(budget={max_refine_bytes / 1048576.0:.2f} MiB)...",
                flush=True,
            )
            ref_spans = [(k["start"], k["end"]) for k in refine_kfs]
            ref_payloads, w_ref = fetch_byte_ranges(
                ppt_entry["url"], ref_spans, headers=ppt_entry["headers"],
                batch_size=20, workers=workers, label="ppt_refine",
                conn_pool=conn_pool, http_stats=http_stats,
            )
            wire_bytes += w_ref
            merged_pairs.extend(zip(refine_kfs, ref_payloads))

        # Deduplicate by sample_idx and sort strictly by true display pts_s
        dedup_map: dict[int, tuple[dict[str, Any], bytes]] = {}
        for kf, pay in merged_pairs:
            dedup_map[int(kf["sample_idx"])] = (kf, pay)
        ordered_pairs = sorted(dedup_map.values(), key=lambda x: (float(x[0]["pts_s"]), int(x[0]["sample_idx"])))
        ordered_kfs = [x[0] for x in ordered_pairs]
        ordered_payloads = [x[1] for x in ordered_pairs]
        del merged_pairs, dedup_map, coarse_payloads

        # Pass 3: stream merged frames in batches of 16 into SlideDeduplicator (frees each batch immediately!)
        dedup = SlideDeduplicator(out_dir=slides_dir, ink_debounce_frames=1)
        ppt_flip_times: list[float] = []
        for idx_f, frame in iter_decoded_annexb_keyframes(ordered_payloads, pv["avcc"], pv["width"], pv["height"], batch_size=16):
            ts = float(ordered_kfs[idx_f]["pts_s"])
            if trim_ppt_margins_flag:
                frame = frame.crop(trim_ppt_margins((0, 0, frame.width, frame.height)))
            ev = dedup.process_frame(frame, lecture_ts=ts)
            if ev == "flip":
                ppt_flip_times.append(ts)
        slide_records = dedup.finalize()
        captured_frames = len(ordered_kfs)
        del ordered_payloads

        # Step 6: Fetch & stream-decode sparse blackboard keyframes aligned to PPT flips
        bb_records = []
        bb_entry = teacher_entry if teacher_entry is not None else (ppt_entry if single_primary_role != "direct_ppt" else None)
        if not no_blackboard and bb_entry is not None:
            tv = bb_entry["video"]
            bb_kfs = _select_blackboard_keyframes(
                tv["keyframes"], ppt_flip_times, max_frames=max_bb_frames, max_duration_s=effective_limit_s
            )
            if bb_kfs:
                print(
                    f"[INFO] [{session_name}] Sparse fetching {len(bb_kfs)}/{len(tv['keyframes'])} teacher/board keyframes "
                    f"({tv['width']}x{tv['height']})...",
                    flush=True,
                )
                bb_spans = [(k["start"], k["end"]) for k in bb_kfs]
                bb_payloads, w_bb = fetch_byte_ranges(
                    bb_entry["url"], bb_spans, headers=bb_entry["headers"],
                    batch_size=15, workers=workers, label="blackboard",
                    conn_pool=conn_pool, http_stats=http_stats,
                )
                wire_bytes += w_bb
                tracker = BlackboardTracker(out_dir=bb_dir)
                flip_idx = 0
                sorted_flips = sorted(ppt_flip_times)
                for idx_b, frame in iter_decoded_annexb_keyframes(bb_payloads, tv["avcc"], tv["width"], tv["height"], batch_size=16):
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
        audio_start_s = float(audio_entry["audio"].get("start_offset_s") or 0.0)
        lecture_captured_sec = round(target_duration_s or mp3_dur_s, 2)
        stop_reason = "max_lecture_minutes_reached" if effective_limit_s > 0.0 else "video_ended"
        savings_ratio = round(max(0.0, 1.0 - (wire_bytes / float(max(1, original_total_bytes)))), 4)

        def _entry_meta(e: dict[str, Any] | None) -> dict[str, Any] | None:
            if e is None:
                return None
            return {
                "width": e["video"]["width"],
                "height": e["video"]["height"],
                "video_codec": e["video"]["codec"],
                "audio_codec": e["audio"]["codec"] if e["audio"] else None,
                "duration_s": e["duration_s"],
                "start_offset_s": e["video"].get("start_offset_s", 0.0),
                "file_bytes": e["total_bytes"],
            }

        manifest: dict[str, Any] = {
            "schema_version": "3.2.0",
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
                "target_range": [0.0, round(target_duration_s, 3)],
                "source_audio_duration_s": round(float(audio_entry["audio"].get("duration_s") or 0.0), 3),
                "audio_start_s": round(audio_start_s, 3),
                "mp3_duration_s": round(mp3_dur_s, 3),
                "playable_audio_range": [round(audio_start_s, 3), round(audio_start_s + mp3_dur_s, 3)],
                "audio_samples_expected": int(audio_stats.get("expected_samples") or 0),
                "audio_samples_received": int(audio_stats.get("received_samples") or 0),
                "is_clipped": bool(effective_limit_s > 0.0),
                "video_only_tail_verified": bool(target_duration_s > 0.0 and mp3_dur_s >= target_duration_s - 1.0),
            },
            "audio": audio_stats,
            "slides": slide_dicts,
            "blackboard": bb_dicts,
            "events": [],
            "sync_points": _build_exact_sync_points(
                mp3_dur_s,
                course_duration_s=target_duration_s,
                audio_start_s=audio_start_s,
                step_s=10.0,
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
                },
            },
        }
        sheets = _rebuild_sheets(artifact_dir, manifest)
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

        if not legacy_flat:
            manifest["promoted_to_current"] = VersionedRunStore.promote_run(
                s_dir, actual_run_id, verdict["capture_status"]
            )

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
