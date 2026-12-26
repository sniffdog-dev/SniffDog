"""Times as the API server writes them."""

from __future__ import annotations

import datetime as dt


def ts(text) -> float | None:
    """Seconds since 1970, or None for what is no time."""
    if not text:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    if isinstance(text, dt.datetime):
        return text.timestamp()
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
