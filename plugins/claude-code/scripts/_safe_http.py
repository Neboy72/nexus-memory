"""Redirect-safe opener for the Claude Code hook scripts (stdlib only).

Mirrors ``nexus_memory.safe_http.open_url``. The hooks are copied into
``~/.claude/plugins`` and run under the system python3, so they cannot import
the ``nexus_memory`` package. The same rule lives here so a redirect can never
carry ``x-nexus-service-key`` to another origin.
"""
from __future__ import annotations

import urllib.parse
import urllib.request


def _origin(url: str):
    """(scheme, host, port) with default ports filled in."""
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, (parsed.hostname or "").lower(), port)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only within the same origin; refuse the rest."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        target = urllib.parse.urljoin(req.full_url, newurl)
        if _origin(req.full_url) != _origin(target):
            return None  # urllib turns this into an HTTPError (30x)
        method = req.get_method()
        if code in (307, 308) and method not in ("GET", "HEAD"):
            return urllib.request.Request(
                target,
                data=req.data,
                headers=dict(req.headers),
                method=method,
                origin_req_host=req.origin_req_host,
                unverifiable=True,
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = urllib.request.build_opener(_SameOriginRedirectHandler())
_ORIGINAL_URLOPEN = urllib.request.urlopen


def open_url(req, timeout=None):
    """Open *req* like ``urlopen``, but never across a cross-origin redirect.

    A monkeypatched ``urllib.request.urlopen`` stays a test seam, exactly as
    in the central helper.
    """
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return _OPENER.open(req, timeout=timeout)
