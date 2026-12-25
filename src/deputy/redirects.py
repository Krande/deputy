"""One opener for every authenticated request: the token stays on the origin it is for.

urllib copies a request's headers onto the request it makes for a redirect,
``Authorization`` included, whatever host the redirect names. An API that answers
with a link to a storage host would hand that host the token.
"""

from __future__ import annotations

import urllib.parse
import urllib.request

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str | None, int | None]:
    """``(scheme, host, port)``, with the scheme's default port filled in."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or _DEFAULT_PORTS.get(parts.scheme)


class _SameOriginAuthorization(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(new.full_url) != _origin(req.full_url):
            new.remove_header("Authorization")
        return new


def open_url(req: urllib.request.Request, **kwargs):
    """``urllib.request.urlopen``, minus ``Authorization`` once a redirect changes origin.

    A redirect within the same scheme, host and port keeps the header. One that
    leaves drops it for the rest of the chain, also if a later hop comes back.
    """
    return urllib.request.build_opener(_SameOriginAuthorization).open(req, **kwargs)
