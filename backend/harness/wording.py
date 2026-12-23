"""The exact change in words, for the person who approves it: every value that will be written, and nothing that a
proposer only claims. Works on a contract's JSON (``FixContract.model_dump``)."""

from __future__ import annotations

import json
import re

from .masking import mask_args, mask_text


# control characters, terminal escapes and the invisible marks that reorder or hide text
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]")


def change_lines(contract: dict) -> list[str]:
    """One line per thing that changes. Proposers write the values, so none of them may hide text, move the cursor
    or pass a second line off as a change of its own."""
    out: list[str] = []
    for line in _lines(contract):
        first, *rest = _HIDDEN.sub("?", line).split("\n")
        out.append(first)
        out += [f"      | {more}" for more in rest]
    return out


def moved_by_itself(contract: dict) -> list[str]:
    """The claimed metrics this change moves whether or not it helps: memory as a share of a limit it sets, and what
    counts as failing once it changes the check. A verdict on one of them is weak proof."""
    moved: set[str] = set()
    for a in contract.get("actions") or []:
        patch = a.get("container_patch") or {}
        if a.get("kind") == "patch_memory_limit" or ((patch.get("resources") or {}).get("limits") or {}).get("memory"):
            moved.add("memory_usage")
        if patch.get("probes"):
            moved |= {"restart_count", "readiness_failures"}
    return [e["metric"] for e in contract.get("expectations") or [] if e.get("metric") in moved]


def history_line(contract: dict) -> str:
    """A shipped change in one line for the history: values of env vars never, and nothing that looks like a secret."""
    actions = []
    for a in contract.get("actions") or []:
        patch = a.get("container_patch")
        if patch:
            program = (patch.get("command") or [""])[0]
            a = {**a, "container_patch": {
                **patch, "env": {k: v if v is None else "…" for k, v in (patch.get("env") or {}).items()},
                **{part: mask_args(patch[part], program) for part in ("command", "args") if patch.get(part)}}}
        actions.append(a)
    lines = [line.strip() for line in change_lines({"actions": actions})]
    return mask_text("; ".join(line for line in lines if line))


def _lines(contract: dict) -> list[str]:
    out: list[str] = []
    for a in contract.get("actions") or []:
        kind, params = a.get("kind") or "", a.get("params") or {}
        where = f"{a.get('namespace')}/{a.get('target')}"
        if a.get("container_patch"):
            out += container_lines(a["container_patch"])
            if a["container_patch"].get("command") is not None or a["container_patch"].get("args") is not None \
                    or a["container_patch"].get("probes"):
                out += _replaced(a)
        elif a.get("scheduling"):
            out += scheduling_lines(where, a["scheduling"]) + _replaced(a)
        elif a.get("strategy"):
            rolling = ", ".join(f"{k}={v}" for k, v in a["strategy"].items() if k != "type" and v is not None)
            out.append(f"  {where}: rollout strategy becomes {a['strategy']['type']}"
                       + (f" ({rolling})" if rolling else ""))
            if a["strategy"]["type"] == "Recreate":
                out.append("  Recreate stops every pod before the new ones start: each rollout is an outage")
            out += _replaced(a)
        elif kind == "rollback_deployment":
            summary, *fields = (a.get("description") or "").split("\n")
            out.append(f"  roll {where} back to revision {params.get('revision')} "
                       f"(now {params.get('from_revision')})" + (f": {summary}" if summary else ""))
            out += [f"    {line}" for line in fields]
        elif kind in _OBJECTS:
            out += _OBJECTS[kind](a.get("namespace"), a.get("target"), a) + _replaced(a)
        elif kind == "restart_deployment":
            out.append(f"  restart {where}")
        elif kind == "scale_deployment":
            to = f"to {params['replicas']} replicas" if "replicas" in params else f"by {params.get('delta')} replicas"
            out.append(f"  scale {where} {to}")
        elif kind == "patch_memory_limit":
            out.append(f"  raise the memory limit of {where} by {params.get('increase_pct')}%")
        elif kind != "notify":
            out.append(f"  {a.get('description') or kind} {params or ''}".rstrip())
    return out


def _replaced(action: dict) -> list[str]:
    said = action.get("description") or ""
    return [f"  {said}"] if said.startswith("replaces ") else []


def _json(value) -> str:
    return json.dumps(value, sort_keys=True)


def _probe(probe: dict) -> str:
    if probe.get("http_get"):
        get = probe["http_get"]
        what = f"{get.get('scheme') or 'HTTP'} GET :{get.get('port')}{get.get('path') or '/'}"
    elif probe.get("exec"):
        what = f"runs {_json(probe['exec'])}"
    elif probe.get("tcp_port") is not None:
        what = f"connects to port {probe['tcp_port']}"
    else:
        what = f"gRPC health on port {probe.get('grpc_port')}"
    timing = ", ".join(f"{k.removesuffix('_seconds').replace('_', ' ')} {v}{'s' if k.endswith('_seconds') else ''}"
                       for k, v in probe.items() if k.endswith(("_seconds", "_threshold")) and v is not None)
    return what + (f" ({timing})" if timing else "")


def scheduling_lines(where: str, patch: dict) -> list[str]:
    out = [f"  {where}: " + (f"remove node selector {k}" if v is None else f"node selector {k}={v}")
           for k, v in sorted((patch.get("node_selector") or {}).items())]
    if patch.get("tolerations") is not None:
        kept = [{k: v for k, v in t.items() if v is not None} for t in patch["tolerations"]]
        out.append(f"  {where}: tolerations become {_json(kept)}")
    if patch.get("affinity") is not None:
        out.append(f"  {where}: affinity becomes {_json(patch['affinity'])}")
    return out


def _service_lines(ns: str, workload: str, action: dict) -> list[str]:
    patch = action["service"]
    where = f"  service {ns}/{patch['name']}:"
    out = []
    if patch.get("selector"):
        out.append(f"{where} selector becomes " + ", ".join(f"{k}={v}" for k, v in sorted(patch["selector"].items())))
    out += [f"{where} port {p['port']}" + (f"/{p['protocol']}" if p.get("protocol") else "")
            + f" sends to {p['target_port']}" for p in patch.get("ports") or []]
    return out


def _configmap_lines(ns: str, workload: str, action: dict) -> list[str]:
    patch = action["configmap"]
    where = f"  configmap {ns}/{patch['name']}:"
    out = [f"{where} remove {k}" if v is None else f"{where} {k}={v}" for k, v in sorted(patch["data"].items())]
    if patch.get("restart"):
        out.append(f"  then restarts {ns}/{workload} so the pods read it (and again if it is undone)")
    return out


def _policy_lines(ns: str, workload: str, action: dict) -> list[str]:
    patch = action["network_policy"]
    out = []
    for direction, peer, traffic in (("ingress", "from", "incoming"), ("egress", "to", "outgoing")):
        rules = patch.get(direction)
        if rules is None:
            continue
        said = [_drop_empty(r) for r in rules]
        out.append(f"  networkpolicy {ns}/{patch['name']}: {direction} rules become {_json(said)}")
        if not said:  # no rule at all: nothing gets through for the pods it selects
            out.append(f"  this blocks all {traffic} traffic of the pods the policy selects")
        elif any(not r.get(peer) and not r.get("ports") for r in said):  # no peer listed means every peer
            out.append(f"  this allows all {traffic} traffic")
        elif any(not r.get(peer) for r in said):
            out.append(f"  this allows {traffic} traffic from anywhere on the listed ports" if peer == "from" else
                       "  this allows outgoing traffic to anywhere on the listed ports")
    return out


def _quota_lines(ns: str, workload: str, action: dict) -> list[str]:
    patch = action["quota"]
    out = [f"  resourcequota {ns}/{patch['name']}: {k} {v}" for k, v in sorted(patch["hard"].items())]
    return out + [f"  this raises the ceiling for every workload in {ns}, not only {workload}",
                  f"  then notes it on {ns}/{workload} so that refused pods are tried again now (nothing restarts)"]


def _drop_empty(value):
    """A dumped rule without its unset fields, spelled as Kubernetes spells them."""
    if isinstance(value, dict):
        return {_KUBE.get(k, k): _drop_empty(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_empty(v) for v in value]
    return value


_KUBE = {"from_": "from", "except_": "except", "pod_selector": "podSelector", "namespace_selector": "namespaceSelector",
         "ip_block": "ipBlock", "match_labels": "matchLabels", "match_expressions": "matchExpressions",
         "end_port": "endPort"}
_OBJECTS = {"patch_service": _service_lines, "patch_configmap": _configmap_lines,
            "patch_networkpolicy": _policy_lines, "patch_quota": _quota_lines}


def container_lines(patch: dict) -> list[str]:
    name, out = patch.get("container"), []
    if patch.get("image"):
        out.append(f"  container {name}: image {patch['image']}")
    for k, v in sorted((patch.get("env") or {}).items()):
        out.append(f"  container {name}: " + (f"unset {k}" if v is None else f"{k}={v}"))
    for section, values in sorted((patch.get("resources") or {}).items()):
        out += [f"  container {name}: {res} {section[:-1]} {qty}" for res, qty in sorted((values or {}).items())]
    for part in ("command", "args"):
        if patch.get(part) is not None:
            out.append(f"  container {name}: {part} become{'s' if part == 'command' else ''} "
                       + (_json(patch[part]) if patch[part] else "the image's own"))
    for kind, probe in sorted((patch.get("probes") or {}).items()):
        out.append(f"  container {name}: {kind} probe " + ("removed" if probe is None else f"becomes {_probe(probe)}"))
    return out
