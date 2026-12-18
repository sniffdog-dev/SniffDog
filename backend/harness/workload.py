"""Which version of a workload a verdict was reached on: a short tag of its containers' images and resources."""

from __future__ import annotations

import hashlib
import json


def version_of(containers: list[dict]) -> str:
    """Twelve hex characters that change when a container's image or resources do, and with nothing else."""
    parts = sorted(
        json.dumps([c.get("name") or "", c.get("image") or "", c.get("resources") or {}], sort_keys=True, default=str)
        for c in containers)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]
