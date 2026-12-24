"""The exact change in words, for the person who approves it: every value that will be written, and nothing that a
proposer only claims. Works on a contract's JSON (``FixContract.model_dump``)."""

from __future__ import annotations

import json
import re

from .masking import mask_args, mask_text
from .spread import FEWEST_COPIES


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


def harm_words(metric: str, now: float, other: float | None, other_side: str = "without it") -> str:
    """What got worse, the way a person says it: "18 restarts with the change, none without it"."""
    def said(value: float | None) -> str:
        if value is None:
            return "unknown"
        if metric == "restart_count":
            return f"{value:.0f}" if value >= 0.5 else "none"
        return {"error_rate": f"{value:.1f}%", "p99_latency": f"{value:.0f} ms", "memory_usage": f"{value:.0f}%", "cpu_usage": f"{value:.0f}%",
                "memory_working_set": f"{value:.0f} MiB"}.get(metric, f"{value:g}")

    name = {"error_rate": "error rate", "p99_latency": "p99 latency", "memory_usage": "memory use", "cpu_usage": "CPU use",
            "memory_working_set": "memory"}.get(metric, metric.replace("_", " "))
    if metric == "restart_count":
        return f"{said(now)} restart{'' if round(now) == 1 else 's'} with the change, {said(other)} {other_side}"
    return f"{name} {said(now)} with the change, {said(other)} {other_side}"


def copies_line(plan: dict | None) -> str:
    """What a test on copies does to the service, for the person who approves it: how many copies, how much of the live
    traffic the changed ones take, and why that many."""
    n = int((plan or {}).get("copies") or 1)
    if (plan or {}).get("against") == "running":  # a restart: fresh pods next to the ones that have been up for a while
        said = (f"tested on {'a fresh copy' if n == 1 else f'{n} fresh copies'} next to the pods that run now, all taking "
                "live traffic")
    elif n == 1:
        said = "tested on a copy next to an unchanged copy, both taking live traffic"
    else:
        said = f"tested on {n} copies next to {n} unchanged ones, all taking live traffic"
    if share := (plan or {}).get("share"):
        said += f"; the changed {'one gets' if n == 1 else 'ones get'} about {share:.0%} of it while the test runs"
    if narrow := (plan or {}).get("narrow"):
        return f"{said}. More copies don't fit ({narrow}), so a small effect may stay undecided"
    spreads = [s["cv"] for s in ((plan or {}).get("spread") or {}).values() if s.get("cv")]
    if n > 1 and spreads:
        said += (f". Its pods differ by {max(spreads):.0%} between themselves"
                 + (", so fewer copies could not tell the change from chance" if n > FEWEST_COPIES else ""))
    return said


def another_version(contract: dict) -> str:
    """What to know where the copies with the change run another version: they use what production uses. "" where they don't."""
    actions = contract.get("actions") or []
    if any(a.get("kind") == "rollback_deployment" or (a.get("container_patch") or {}).get("image") for a in actions):
        return ("The copies with the change run another version against the same databases and queues as production: what it "
                "changes there stays.")
    return ""


def some_pods(plan: dict, names: list[str] | None = None) -> str:
    """The pods that get a change first, as a person knows them: "db-4", "the pods on node-3 and node-7", "2 of its pods"."""
    chosen = names or plan.get("changed") or []
    if not chosen or plan.get("kind") == "deployment":
        return "that pod" if plan["size"] == 1 else f"those {plan['size']} pods"
    if len(chosen) > 3:
        chosen = [*chosen[:2], f"{len(chosen) - 2} more"]
    listed = chosen[0] if len(chosen) == 1 else ", ".join(chosen[:-1]) + f" and {chosen[-1]}"
    if plan.get("kind") == "daemonset" and not names:
        return f"the pod{'' if len(chosen) == 1 else 's'} on {listed}"
    return listed


def part_lines(plan: dict, follows: bool = False) -> list[str]:
    """What a test on a part of the workload's own pods does to production, for the person who says yes to it: which pods
    change, that others restart, how it goes back, and what comes after. One thing a line. ``follows``: this one yes is for
    the rest of the pods too."""
    from .kinds import target, where

    n, size, beside = plan["of"], plan["size"], plan["beside"]
    rest, them = n - size, some_pods(plan)
    named = f": {them}" if plan.get("changed") else ""
    fair = "once, so that young pods are compared with young ones"
    others = (f"The other one keeps its version and restarts {fair}" if rest == 1 else
              f"The other {rest} keep their version and restart {fair}" if rest == beside else
              f"The other {rest} keep their version; {beside} of them restart {fair}")
    out = [f"This changes {size} of the {n} pods of {where(plan['namespace'], target(plan['kind'], plan['name']))} itself{named}.",
           f"{others}."]
    if beside < 2:
        out.append("One pod against one can show an improvement, but never prove it.")
    if plan["kind"] == "daemonset":
        out.append("A node that joins during these minutes gets the change too; then the test ends, and everything goes back.")
    goes, keeps, it = ("goes", "keeps", "it") if size == 1 else ("go", "keep", "they")
    out.append(f"If it does not help, {them} {goes} back by {'itself' if size == 1 else 'themselves'}, even if this computer is gone "
               "by then." if plan.get("back_alone") else
               f"If it does not help, {them} {'is' if size == 1 else 'are'} put back from here: leave this computer on until the test "
               f"is over ({plan.get('missing') or 'no timer can be set in the cluster'}).")
    out.append(f"If it helps, the other {'one follows' if rest == 1 else f'{rest} follow'}, checked before and after." if follows else
               f"If it helps, {them} {keeps} it for an hour, for you to ship it to the rest or not; then {it} {goes} back too."
               if plan.get("stays") else
               f"If it helps, {it} {goes} back as well, and shipping it to all {n} is your next decision.")
    return out


def part_line(plan: dict) -> str:
    return " ".join(part_lines(plan))


def ship_lines(part: dict) -> list[str]:
    """What shipping a fix does that was tested on a part of the workload's own pods."""
    from .kinds import target, where

    whole, rest = where(part["namespace"], target(part["kind"], part["name"])), part["of"] - part["size"]
    first = (f"The other {rest} pods of {whole} get the change now." if rest > 1 else f"The other pod of {whole} gets the change now."
             ) if part.get("state") == "held" else f"This changes all {part['of']} pods of {whole} itself."
    return [first, "It is checked before and after, and undone on all of them if it does not hold."]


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
