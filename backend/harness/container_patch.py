"""Apply a ContainerPatch to a pod spec: the one place that knows how image, env and resources change.

Pure functions over the Kubernetes API's JSON (camelCase dicts), so the executors, the canary arms and
the GitOps writer all change a container the same way.
"""

from __future__ import annotations

import copy

from .checks.nodes import quantity
from .contract import ContainerPatch, SchedulingPatch


class PatchError(ValueError):
    """The patch cannot be applied to this pod spec (e.g. no such container)."""


def container_names(deployment: dict) -> list[str]:
    containers = (((deployment.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    return [c.get("name", "") for c in containers]


def apply_container_patch(pod_spec: dict, patch: ContainerPatch) -> dict:
    """A copy of ``pod_spec`` with ``patch`` applied to its named container."""
    out = copy.deepcopy(pod_spec)
    containers = out.get("containers") or []
    target = next((c for c in containers if c.get("name") == patch.container), None)
    if target is None:
        names = ", ".join(c.get("name", "?") for c in containers) or "no containers"
        raise PatchError(f"no container '{patch.container}' in this workload; it has: {names}")
    if patch.image:
        target["image"] = patch.image
    if patch.env:  # each in its place: a variable can only use those that come before it
        env, new = [], {k: {"name": k, "value": v} for k, v in patch.env.items() if v is not None}
        for e in target.get("env") or []:
            if e.get("name") not in patch.env:
                env.append(e)
            elif e["name"] in new:
                env.append(new.pop(e["name"]))
        target["env"] = [*env, *new.values()]
    for section, values in patch.resources.items():
        if values:
            target.setdefault("resources", {}).setdefault(section, {}).update(values)
    for field in ("command", "args"):
        value = getattr(patch, field)
        if value is None:
            continue
        if value:
            target[field] = list(value)
        else:
            target.pop(field, None)
    for name, probe in patch.probes.items():
        if probe is None:
            target.pop(f"{name}Probe", None)
        else:
            target[f"{name}Probe"] = probe.spec()
    return out


def same_container(one: dict, other: dict) -> bool:
    """Whether two versions of a container are the same to Kubernetes: 1024Mi is 1Gi, and the order of settings doesn't matter."""
    def plain(c: dict) -> dict:
        sizes = {part: {k: quantity(v) if quantity(v) is not None else v for k, v in (values or {}).items()}
                 for part, values in (c.get("resources") or {}).items() if isinstance(values, dict)}
        return {**{k: v for k, v in c.items() if v not in (None, [], {})}, "env": {e.get("name"): e for e in c.get("env") or []},
                "resources": {part: values for part, values in sizes.items() if values}}
    return plain(one) == plain(other)


SCHEDULING_FIELDS = ("nodeSelector", "tolerations", "affinity")


def apply_scheduling(pod_spec: dict, patch: SchedulingPatch) -> dict:
    """A copy of ``pod_spec`` with the scheduling change."""
    out = copy.deepcopy(pod_spec)
    if patch.node_selector:
        selector = {**(out.get("nodeSelector") or {}), **patch.node_selector}
        out["nodeSelector"] = {k: v for k, v in selector.items() if v is not None}
    if patch.tolerations is not None:
        out["tolerations"] = [t.spec() for t in patch.tolerations]
    if patch.affinity is not None:
        out["affinity"] = copy.deepcopy(patch.affinity)
    for field in SCHEDULING_FIELDS:
        if not out.get(field):
            out.pop(field, None)
    return out
