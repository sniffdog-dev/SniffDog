"""Which version of a workload a verdict was reached on: a short tag of its containers' images and resources."""

from __future__ import annotations

import hashlib
import json
import re


RESTARTS = ("kubectl.kubernetes.io/restartedAt", "sniffdog.ai/restartedAt")  # a restart changes nothing that runs
OWN_LABELS = ("pod-template-hash", "sniffdog.io/arm", "sniffdog.io/contract")


def pods_of(template: dict) -> dict:
    """What decides how a workload's pods run: the pod spec as the API server stores it, and the labels and notes other
    software in the cluster reads. Without what a rollout, a restart or being a test copy adds."""
    meta = template.get("metadata") or {}
    return {"pod": template.get("spec") or {},
            "labels": {k: v for k, v in (meta.get("labels") or {}).items() if k not in OWN_LABELS},
            "annotations": {k: v for k, v in (meta.get("annotations") or {}).items() if k not in RESTARTS}}


def pods_version(pods: dict) -> str:
    """The full fingerprint of ``pods_of``: two workloads with the same one run the same thing."""
    same = {k: pods.get(k) or {} for k in ("pod", "labels", "annotations")}
    return hashlib.sha256(json.dumps(same, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def version_of(containers: list[dict]) -> str:
    """Twelve hex characters that change when a container's image or resources do, and with nothing else."""
    parts = sorted(
        json.dumps([c.get("name") or "", c.get("image") or "", c.get("resources") or {}], sort_keys=True, default=str)
        for c in containers)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]


# ── our own test copies are no incidents ──

_COPY_LABELS = ("sniffdog.io/arm", "sniffdog.io/tune-arm", "sniffdog.io/undo-part")  # the last: an undo timer's trial run
_COPY = re.compile(r".-(?:sd[tb][0-9a-f]{6}|tu[a-hjkmnp-z2-9]{4}[0-9]{1,2})(?:-timer)?(?:-[a-z0-9]{5,10}(?:-[a-z0-9]{5})?)?$")

_TRIAL = re.compile(r"sniffdog-undo-[a-z0-9]{4,12}-(?:check|keeper)(?:-[a-z0-9]{5})?")


def is_copy(obj: dict) -> bool:
    """Whether this is a test copy, or an event about one: what happens to it is a result, not an incident."""
    about = obj.get("involvedObject") or obj.get("regarding")
    if about:
        return copy_name(about.get("name") or "")
    return any(k in ((obj.get("metadata") or {}).get("labels") or {}) for k in _COPY_LABELS)


def copy_name(name: str) -> bool:
    """The same from the name of a copy or of one of its pods, for what is gone."""
    return bool(_COPY.search(name) or _TRIAL.fullmatch(name))
