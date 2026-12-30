"""Shared redirect policy for MP4 probes, ranges and full downloads."""

import urllib.parse
import urllib.request


def _origin_tuple(url: str) -> tuple[str, str, int]:
    p = urllib.parse.urlparse(url)
    scheme = (p.scheme or "http").lower()
    host = (p.hostname or "").lower()
    port = p.port if p.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _strip_sensitive_cross_origin(headers: dict[str, str], old_url: str, new_url: str) -> dict[str, str]:
    if _origin_tuple(old_url) == _origin_tuple(new_url):
        return dict(headers)
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in ("cookie", "authorization", "proxy-authorization")
    }


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strips Cookie/Authorization headers on any cross-origin redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        new_req.headers = _strip_sensitive_cross_origin(new_req.headers, req.full_url, new_req.full_url)
        new_req.unredirected_hdrs = _strip_sensitive_cross_origin(
            new_req.unredirected_hdrs, req.full_url, new_req.full_url
        )
        if req.get_method() == "HEAD":
            new_req.method = "HEAD"
        return new_req


def open_media(request: urllib.request.Request, *, timeout: float):
    return urllib.request.build_opener(_SafeRedirectHandler).open(request, timeout=timeout)
