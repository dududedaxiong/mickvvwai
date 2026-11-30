"""Transient-error classification for auxiliary calls (retry routing).

Split out of agent/auxiliary_client.py (facade + siblings layout, see root
AGENTS.md): these three helpers decide whether a failed auxiliary attempt is
worth one same-provider retry. Behaviour lives here, never in the facade.
``_is_connection_error`` late-imports ``_contains_any`` from the facade
(cycle guard).
"""

from __future__ import annotations

import contextlib
from typing import Any

def _is_connection_error(exc: Exception) -> bool:
    """Connection/network errors (endpoint unreachable), as opposed to 4xx/5xx API errors."""
    # Late import: facade cycle guard (see root AGENTS.md).
    from agent.auxiliary_client import _contains_any
    with contextlib.suppress(ImportError):
        from openai import APIConnectionError, APITimeoutError
        if isinstance(exc, (APIConnectionError, APITimeoutError)):
            return True
    if _contains_any(type(exc).__name__, ("Connection", "Timeout", "DNS", "SSL")):
        return True
    return _contains_any(str(exc).lower(), (
        "connection refused", "name or service not known", "no route to host",
        "network is unreachable", "timed out", "connection reset",
        # httpcore/httpx premature stream close — transient, retry/reroute.
        "incomplete chunked read", "peer closed connection", "response ended prematurely",
        "unexpected eof", "remoteprotocolerror", "localprotocolerror",
    ))


def _exc_http_status(exc: Exception) -> Any:
    """HTTP status on the exception itself or on its ``response`` (None when neither carries one)."""
    return getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)


def _is_transient_transport_error(exc: Exception) -> bool:
    """One-off transport blip worth retrying on the SAME provider: connection/stream-close errors plus pure 5xx/408/425.

    Deliberately narrow: payment/auth/rate-limit errors switch provider, refresh creds, or rotate the pool.
    425 (Too Early) joins the table (weave retries it; no competing machinery claims it). 429 stays OUT
    even though weave retries it: a 429 is a rate limit here, and the recovery path rotates credentials
    on it (``_recover_provider_pool`` → ``_rotate(429)``) while a billing-flavoured 429 is a payment
    error (``_is_payment_error``) — a same-provider retry would re-hit the same exhausted quota instead
    of rotating, so 429 keeps going straight to the fallback ladder.
    """
    if _is_connection_error(exc):
        return True
    status = _exc_http_status(exc)
    return isinstance(status, int) and (status in (408, 425) or 500 <= status < 600)
