"""Redirect-safe HTTP helpers for requests carrying credentials.

Invariant: an ``Authorization`` header is never sent to a different origin
(scheme, host or port) after a redirect. Same-origin redirects stay allowed;
a redirect to another origin is refused before the new request is sent.

Why: ``urllib.request.urlopen`` follows redirects and copies every header
except ``content-length``/``content-type`` onto the new request, so a 302 to
another server would receive the token. ``requests`` strips the header on a
host change, but keeps it on an http->https upgrade or a port change and
still follows the redirect; its origin comparison is stricter here.
"""
from __future__ import annotations

import urllib.parse
import urllib.request

import requests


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
        return super().redirect_request(req, fp, code, msg, headers, target)


_OPENER = None
_ORIGINAL_URLOPEN = urllib.request.urlopen


def open_url(req: urllib.request.Request, timeout):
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


class _OriginSafeSession(requests.Session):
    """A requests Session that strips Authorization on any origin change."""

    def should_strip_auth(self, old_url, new_url):  # noqa: D102
        return _origin(old_url) != _origin(new_url)


_ORIGINAL_REQUESTS_POST = requests.post


def requests_post(url: str, **kwargs):
    """``requests.post`` that never forwards Authorization across origins.

    A monkeypatched ``requests.post`` stays the seam, as in the other tests.
    """
    if requests.post is not _ORIGINAL_REQUESTS_POST:
        return requests.post(url, **kwargs)
    with _OriginSafeSession() as session:
        return session.post(url, **kwargs)
