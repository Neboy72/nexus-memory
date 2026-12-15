"""Redirect-safe HTTP helpers for requests carrying credentials.

Invariant: an ``Authorization`` header is never sent to a different origin
(scheme, host or port) after a redirect. Same-origin redirects stay allowed;
a redirect to another origin is refused before the new request is sent.

Why: ``urllib.request.urlopen`` follows redirects and copies every header
except ``content-length``/``content-type`` onto the new request, so a 302 to
another server would receive the token. ``requests`` strips the header on a
host or port change, but deliberately keeps it on an http->https upgrade of
the default port and still follows the redirect; its origin comparison is
stricter here.
"""
from __future__ import annotations

import urllib.parse
import urllib.request

try:  # stdlib-only scripts import open_url; requests is only needed below
    import requests
except ImportError:  # pragma: no cover - optional for standalone tools
    requests = None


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
            return None  # urllib turns this into an HTTPError (302)
        method = req.get_method()
        if code in (307, 308) and method not in ("GET", "HEAD"):
            # urllib only follows 307/308 for GET/HEAD; for a POST it raises
            # instead of keeping the method and body as the codes require.
            return urllib.request.Request(
                target,
                data=req.data,
                headers=dict(req.headers),
                method=method,
                origin_req_host=req.origin_req_host,
                unverifiable=True,
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = None
_ORIGINAL_URLOPEN = urllib.request.urlopen


def open_url(req: "urllib.request.Request | str", timeout):
    """Open *req* like ``urlopen``, but never across a cross-origin redirect.

    ``urllib.request.urlopen`` stays the seam: tests (and embedders) that
    monkeypatch it are honoured; production uses the guarded opener.
    """
    global _OPENER
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_SameOriginRedirectHandler())
    return _OPENER.open(req, timeout=timeout)


if requests is not None:
    class _OriginSafeSession(requests.Session):
        """A requests Session that strips Authorization on any origin change."""

        def should_strip_auth(self, old_url, new_url):  # noqa: D102
            return _origin(old_url) != _origin(new_url)

    _ORIGINAL_REQUESTS_POST = requests.post
    _requests = requests

    def requests_post(url: str, **kwargs):
        """``requests.post`` that never forwards Authorization across origins.

        A monkeypatched ``requests.post`` stays the seam, as in the other tests.
        """
        if _requests.post is not _ORIGINAL_REQUESTS_POST:
            return _requests.post(url, **kwargs)
        with _OriginSafeSession() as session:
            return session.post(url, **kwargs)
else:  # pragma: no cover - only reached without requests installed
    def requests_post(url: str, **kwargs):
        raise RuntimeError("requests ist nicht installiert")
