"""Kubernetes objects as an agent reads them: what can break a workload, compact, and with credentials masked.

Every function takes API-shaped dicts (camelCase) and returns a plain dict. Secrets are never read: only the names a
workload refers to them by appear. Annotations are left out (``last-applied-configuration`` repeats every value).
"""

from __future__ import annotations

import copy
import datetime as _dt
from types import SimpleNamespace

from .masking import mask_args, mask_config, mask_text, mask_value
from .undo import REVISION, _short_image, _strip_template, describe_template

VALUE_LIMIT = 200
FILE_LIMIT = 1500
CONFIG_LIMIT = 4000  # all values of one ConfigMap together
ENV_LIMIT = 60
HISTORY_LIMIT = 5


def as_dict(obj):
    """A Kubernetes object as its API JSON, whether it came as a client model, a dict or a test's stand-in."""
    if isinstance(obj, dict):
        return {k: as_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [as_dict(v) for v in obj]
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    if hasattr(obj, "openapi_types"):
        from kubernetes.client import ApiClient

        return ApiClient().sanitize_for_serialization(obj)
    if isinstance(obj, SimpleNamespace):
        return {_camel(k): as_dict(v) for k, v in vars(obj).items() if v is not None}
    return obj


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(w[:1].upper() + w[1:] for w in rest)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"… [{len(text) - limit} more]"


def compact(obj: dict) -> dict:
    """Without the empty parts."""
    return {k: v for k, v in obj.items() if v not in (None, "", [], {})}


def env_view(container: dict, limit: int = VALUE_LIMIT) -> list[dict]:
    out = []
    for e in (container.get("env") or [])[:ENV_LIMIT]:
        name = e.get("name", "")
        src = e.get("valueFrom") or {}
        if src:
            if src.get("secretKeyRef"):
                ref = src["secretKeyRef"]
                out.append({"name": name, "from": f"secret {ref.get('name')}/{ref.get('key')}"})
            elif src.get("configMapKeyRef"):
                ref = src["configMapKeyRef"]
                out.append({"name": name, "from": f"configmap {ref.get('name')}/{ref.get('key')}"})
            else:
                field = (src.get("fieldRef") or {}).get("fieldPath") or (src.get("resourceFieldRef") or {}).get(
                    "resource")
                out.append({"name": name, "from": f"pod {field}"})
            continue
        out.append({"name": name, "value": _cut(mask_value(name, str(e.get("value") or "")) or "", limit)})
    extra = len(container.get("env") or []) - ENV_LIMIT
    if extra > 0:
        out.append({"name": f"(+{extra} more settings)"})
    return out


def probe_view(probe: dict | None) -> dict | None:
    if not probe:
        return None
    out = copy.deepcopy(probe)
    exe = out.get("exec")
    if exe and exe.get("command"):
        exe["command"] = mask_args(exe["command"])
    get = out.get("httpGet")
    if get:
        if get.get("path"):
            get["path"] = mask_text(str(get["path"]))
        for header in get.get("httpHeaders") or []:
            header["value"] = mask_value(header.get("name", ""), header.get("value"))
    return out


def container_view(c: dict, limit: int = VALUE_LIMIT) -> dict:
    command = c.get("command") or []
    env_from = []
    for src in c.get("envFrom") or []:
        for key, kind in (("configMapRef", "configmap"), ("secretRef", "secret")):
            if src.get(key):
                env_from.append(f"{kind} {src[key].get('name')}" + (f" (prefix {src['prefix']})" if src.get("prefix")
                                                                    else ""))
    res = c.get("resources") or {}
    return compact({
        "name": c.get("name"), "image": c.get("image"),
        "command": [_cut(a, limit * 2) for a in mask_args(command)],
        "args": [_cut(a, limit * 2) for a in mask_args(c.get("args") or [], program=command[0] if command else "")],
        "env": env_view(c, limit), "env_from": env_from,
        "resources": {"limits": res.get("limits"), "requests": res.get("requests")},
        "ports": [compact({"containerPort": p.get("containerPort"), "name": p.get("name")})
                  for p in c.get("ports") or []],
        "readiness_probe": probe_view(c.get("readinessProbe")),
        "liveness_probe": probe_view(c.get("livenessProbe")),
        "startup_probe": probe_view(c.get("startupProbe")),
        "volume_mounts": [f"{m.get('name')} at {m.get('mountPath')}"
                          + (f" (subPath {m['subPath']})" if m.get("subPath") else "")
                          for m in c.get("volumeMounts") or []],
    })


def volume_view(volume: dict) -> str:
    name = volume.get("name")
    if volume.get("configMap"):
        return f"{name}: configmap {volume['configMap'].get('name')}"
    if volume.get("secret"):
        return f"{name}: secret {volume['secret'].get('secretName')}"
    if volume.get("persistentVolumeClaim"):
        return f"{name}: claim {volume['persistentVolumeClaim'].get('claimName')}"
    kind = next((k for k in volume if k != "name"), "?")
    return f"{name}: {kind}"


def scheduling_view(pod: dict) -> dict:
    return compact({"nodeSelector": pod.get("nodeSelector"), "tolerations": pod.get("tolerations"),
                    "affinity": pod.get("affinity"), "nodeName": pod.get("nodeName"),
                    "topologySpreadConstraints": pod.get("topologySpreadConstraints"),
                    "priorityClassName": pod.get("priorityClassName")})


def selects(selector: dict | None, labels: dict | None) -> bool:
    return bool(selector) and all((labels or {}).get(k) == v for k, v in selector.items())


def template_labels(dep: dict) -> dict:
    return (((dep.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}


def endpoint_counts(slices: list[dict]) -> dict:
    ready = not_ready = 0
    for s in slices:
        for e in s.get("endpoints") or []:
            if (e.get("conditions") or {}).get("ready") is False:
                not_ready += 1
            else:
                ready += 1
    return {"ready": ready, "not_ready": not_ready}


def service_view(svc: dict, endpoints: dict | str | None = None) -> dict:
    meta, spec = svc.get("metadata") or {}, svc.get("spec") or {}
    return compact({
        "name": meta.get("name"), "type": spec.get("type"),
        "headless": True if spec.get("clusterIP") == "None" else None,
        "selector": spec.get("selector"),
        "ports": [compact({"name": p.get("name"), "port": p.get("port"), "targetPort": p.get("targetPort"),
                           "protocol": p.get("protocol")}) for p in spec.get("ports") or []],
        "endpoints": endpoints,
    })


def configmap_view(cm: dict, *, values: bool = True) -> dict:
    meta, data = cm.get("metadata") or {}, cm.get("data") or {}
    out = {"name": meta.get("name"), "immutable": cm.get("immutable") or None,
           "binary_keys": sorted(cm.get("binaryData") or {})}
    if values:
        room, shown = CONFIG_LIMIT, {}
        for key, value in data.items():
            text = _cut(mask_config(key, str(value)), min(FILE_LIMIT, max(room, 0))) if room > 0 else "(not shown: too long)"
            shown[key], room = text, room - len(text)
        out["data"] = shown
    else:
        out["keys"] = sorted(data)
    return compact(out)


def policy_view(policy: dict) -> dict:
    meta, spec = policy.get("metadata") or {}, policy.get("spec") or {}
    return compact({"name": meta.get("name"), "podSelector": spec.get("podSelector") or {"matches": "every pod"},
                    "policyTypes": spec.get("policyTypes"), "ingress": spec.get("ingress"), "egress": spec.get("egress")})


def quota_view(quota: dict) -> dict:
    meta, status = quota.get("metadata") or {}, quota.get("status") or {}
    return compact({"name": meta.get("name"), "hard": (quota.get("spec") or {}).get("hard"),
                    "used": status.get("used"), "scopes": (quota.get("spec") or {}).get("scopes")})


def owned_by(obj: dict, owner_uid: str, kind: str = "Deployment") -> bool:
    return any(o.get("kind") == kind and o.get("uid") == owner_uid
               for o in (obj.get("metadata") or {}).get("ownerReferences") or [])


def revision_of(obj: dict) -> int:
    value = ((obj.get("metadata") or {}).get("annotations") or {}).get(REVISION)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def revisions(dep: dict, replicasets: list[dict]) -> list[dict]:
    """The Deployment's own ReplicaSets, newest revision first."""
    uid = (dep.get("metadata") or {}).get("uid")
    mine = [r for r in replicasets if uid and owned_by(r, uid) and revision_of(r)]
    return sorted(mine, key=revision_of, reverse=True)


def template_differences(current: dict, other: dict) -> list[str]:
    """What another pod template changes compared with the current one: names, never values."""
    a, b = _strip_template(current), _strip_template(other)
    if a == b:
        return []
    words = [w for w in describe_template(a, b) if w != "pod template changed"]
    pa, pb = a.get("spec") or {}, b.get("spec") or {}
    for key in ("nodeSelector", "tolerations", "affinity", "volumes", "initContainers", "serviceAccountName"):
        if pa.get(key) != pb.get(key):
            words.append(f"{key} differs")
    return words or ["pod template differs"]


def kept_revisions(obj: dict, items: list[dict]) -> dict[int, dict]:
    """{revision: an object that holds its pod template} of a StatefulSet or DaemonSet. Kubernetes keeps each as the patch
    that would bring it back, in a ControllerRevision the workload owns."""
    uid = (obj.get("metadata") or {}).get("uid")
    out = {}
    for r in items:
        if not uid or not any(o.get("uid") == uid for o in (r.get("metadata") or {}).get("ownerReferences") or []):
            continue
        template = copy.deepcopy(((r.get("data") or {}).get("spec") or {}).get("template") or {})
        template.pop("$patch", None)
        out[int(r.get("revision") or 0)] = {"spec": {"template": template}}
    return out


def kept_history_view(obj: dict, items: list[dict]) -> list[dict]:
    """``history_view`` for a StatefulSet or DaemonSet: going back makes a revision the newest one again."""
    kept, template = kept_revisions(obj, items), (obj.get("spec") or {}).get("template") or {}
    newest = max(kept, default=0)
    return [compact({
        "revision": n, "current": n == newest or None,
        "images": [_short_image(c.get("image")) for c in (theirs.get("spec") or {}).get("containers") or []],
        "differs_from_current": None if n == newest else template_differences(template, theirs),
    }) for n in sorted(kept, reverse=True)[:HISTORY_LIMIT] for theirs in [kept[n]["spec"]["template"]]]


def history_view(dep: dict, replicasets: list[dict]) -> list[dict]:
    current = revision_of(dep)
    template = (dep.get("spec") or {}).get("template") or {}
    out = []
    for rs in revisions(dep, replicasets)[:HISTORY_LIMIT]:
        spec = rs.get("spec") or {}
        theirs = spec.get("template") or {}
        n = revision_of(rs)
        out.append(compact({
            "revision": n, "current": n == current or None,
            "images": [_short_image(c.get("image")) for c in (theirs.get("spec") or {}).get("containers") or []],
            "replicas": spec.get("replicas"), "ready": (rs.get("status") or {}).get("readyReplicas") or 0,
            "differs_from_current": None if n == current else template_differences(template, theirs),
        }))
    return out


def deployment_view(dep: dict, *, limit: int = VALUE_LIMIT) -> dict:
    """The Deployment itself: replicas, containers, scheduling, strategy and conditions (no other objects)."""
    spec, status = dep.get("spec") or {}, dep.get("status") or {}
    pod = (spec.get("template") or {}).get("spec") or {}
    return {
        "replicas": {"desired": spec.get("replicas"), "ready": status.get("readyReplicas"),
                     "available": status.get("availableReplicas")},
        "selector": (spec.get("selector") or {}).get("matchLabels"),
        "containers": [container_view(c, limit) for c in pod.get("containers") or []],
        "conditions": [compact({"type": c.get("type"), "status": c.get("status"), "reason": c.get("reason"),
                                "message": mask_text(c.get("message") or "") if c.get("status") != "True" else None})
                       for c in status.get("conditions") or []],
        **compact({
            "pod_labels": template_labels(dep),
            "init_containers": [container_view(c, limit) for c in pod.get("initContainers") or []],
            "scheduling": scheduling_view(pod),
            "strategy": spec.get("strategy") or spec.get("updateStrategy"),
            "volumes": [volume_view(v) for v in pod.get("volumes") or []],
            "storage": [compact({"name": (v.get("metadata") or {}).get("name"),
                                 "size": (((v.get("spec") or {}).get("resources") or {}).get("requests") or {}).get("storage")})
                        for v in spec.get("volumeClaimTemplates") or []],
            "service_account": pod.get("serviceAccountName"),
            "paused": spec.get("paused"),
        }),
    }
