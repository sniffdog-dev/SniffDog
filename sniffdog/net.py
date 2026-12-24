"""HTTP the way a person's machine does it: with the certificates it trusts, and straight to servers on the machine itself."""

from __future__ import annotations

import os
import ssl

from .later import httpx


def trusted():
    """What to check certificates against (httpx's ``verify``): what this machine trusts, a company's own certificate included.
    httpx alone knows only the public ones, so behind a company's proxy it fails where every browser works."""
    if os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR"):
        return True  # httpx reads both
    try:
        import truststore
    except ImportError:
        return True
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def nearby(url: str, timeout: float) -> httpx.Response:
    """Ask a server on this machine: never through a proxy, and without loading certificates for a plain http address, which
    takes half a second."""
    with httpx.Client(timeout=timeout, trust_env=False, verify=trusted() if url.startswith("https:") else False) as http:
        return http.get(url)
