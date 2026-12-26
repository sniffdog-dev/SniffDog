"""Sniffdog tests a fix on a copy of a workload. When such a copy fails, that is a result and no incident."""

from __future__ import annotations

import re

_OURS = "sniffdog.io/"
_NAME = re.compile(r".-(?:sd[tb][0-9a-f]{6}|tu[a-hjkmnp-z2-9]{4}[0-9]{1,2})(?:-timer)?(?:-[a-z0-9]{5,10}(?:-[a-z0-9]{5})?)?$")


def is_copy(obj: dict) -> bool:
    """Whether this is a test copy, or an event about one (its pods may be gone, so only the name is left)."""
    about = obj.get("involvedObject") or obj.get("regarding")
    if about:
        return bool(_NAME.search(about.get("name") or ""))
    return any(k.startswith(_OURS) for k in (obj.get("metadata") or {}).get("labels") or {})
